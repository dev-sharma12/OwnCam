package com.owncam;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CameraMetadata;
import android.hardware.camera2.CaptureRequest;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.Log;
import android.view.Surface;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.util.Collections;
import java.util.Set;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

/**
 * Foreground service that streams the phone cameras to the PC as raw Annex-B
 * H.264 over TCP. Works over USB (adb forward), home Wi-Fi, or the phone's
 * own hotspot - the server listens on every interface.
 *
 *   :8080  main camera   (always on; 'F'/'B' commands switch front/back)
 *   :8081  second camera (the OPPOSITE lens; only runs while a PC is connected
 *                         to this port -> front + back at the same time)
 *   :8079  UDP discovery ("OWNCAM?" -> "OWNCAM!model") so the PC can find us
 *
 * Latency: every client has a small frame queue. If the network falls behind,
 * the backlog is thrown away and a fresh keyframe is requested, so delay can
 * never pile up.
 */
public class StreamService extends Service {

    private static final String TAG = "OwnCam";
    static final int PORT = 8080, PORT2 = 8081, DISCOVERY_PORT = 8079;
    private static final String CH = "owncam";
    /** Max encoded frames waiting per client before we drop to a keyframe. */
    private static final int MAX_QUEUE = 8;

    // Shown by CameraStreamActivity.
    static volatile boolean alive = false;
    static volatile String status1 = "Starting...";
    static volatile String status2 = "";

    private int frameRate = 30;
    private final Pipe main = new Pipe("main", PORT);
    private final Pipe second = new Pipe("second", PORT2);

    private HandlerThread camThread;
    private Handler camHandler;
    private CameraManager cameraManager;
    private DatagramSocket discoverySocket;
    private PowerManager.WakeLock wakeLock;
    private WifiManager.WifiLock wifiLock;
    private volatile boolean running = true;
    private boolean started = false;

    // Flash (torch) - controlled from the PC ('T' on, 't' off) or the app button.
    static volatile StreamService instance;
    static volatile boolean torch = false;

    static void setTorch(boolean on) {
        torch = on;
        StreamService s = instance;
        if (s != null && s.camHandler != null) s.camHandler.post(s::applyTorch);
    }

    private boolean hasFlash(Pipe p) {
        try {
            String id = pickCameraId(p.facing);
            Boolean f = id == null ? null : cameraManager.getCameraCharacteristics(id)
                    .get(CameraCharacteristics.FLASH_INFO_AVAILABLE);
            return f != null && f;
        } catch (Exception e) { return false; }
    }

    /** Camera thread: push the current torch state into the running stream. */
    private void applyTorch() {
        for (Pipe p : new Pipe[]{main, second}) {
            try {
                if (p.session == null || p.req == null || !hasFlash(p)) continue;
                p.req.set(CaptureRequest.FLASH_MODE, torch
                        ? CaptureRequest.FLASH_MODE_TORCH : CaptureRequest.FLASH_MODE_OFF);
                p.session.setRepeatingRequest(p.req.build(), null, camHandler);
            } catch (Exception e) {
                Log.w(TAG, p.name + ": torch failed", e);
            }
        }
        updateStatus();
    }

    // Exposure - controlled from the PC only.
    //   'E' + 1 signed byte = exposure compensation in tenths of an EV (-25 = -2.5 EV)
    //   'X' = AE lock on, 'x' = AE lock off
    static volatile int evTenths = 0;
    static volatile boolean aeLock = false;

    static void setExposure(int tenths) {
        evTenths = tenths;
        StreamService s = instance;
        if (s != null && s.camHandler != null) s.camHandler.post(s::applyExposureAll);
    }

    static void setAeLock(boolean on) {
        aeLock = on;
        StreamService s = instance;
        if (s != null && s.camHandler != null) s.camHandler.post(s::applyExposureAll);
    }

    /** Write the EV / AE-lock values (converted to this lens' steps) into a request. */
    private void putExposure(Pipe p, CaptureRequest.Builder req) {
        try {
            String id = pickCameraId(p.facing);
            if (id == null) return;
            CameraCharacteristics cc = cameraManager.getCameraCharacteristics(id);
            android.util.Range<Integer> range =
                    cc.get(CameraCharacteristics.CONTROL_AE_COMPENSATION_RANGE);
            android.util.Rational step =
                    cc.get(CameraCharacteristics.CONTROL_AE_COMPENSATION_STEP);
            if (range != null && step != null && step.floatValue() > 0) {
                int idx = Math.round((evTenths / 10f) / step.floatValue());
                idx = Math.max(range.getLower(), Math.min(range.getUpper(), idx));
                req.set(CaptureRequest.CONTROL_AE_EXPOSURE_COMPENSATION, idx);
            }
            Boolean lockOk = cc.get(CameraCharacteristics.CONTROL_AE_LOCK_AVAILABLE);
            if (lockOk == null || lockOk) req.set(CaptureRequest.CONTROL_AE_LOCK, aeLock);
        } catch (Exception e) {
            Log.w(TAG, p.name + ": exposure settings failed", e);
        }
    }

    /** Camera thread: push the current exposure settings into the running stream(s). */
    private void applyExposureAll() {
        for (Pipe p : new Pipe[]{main, second}) {
            try {
                if (p.session == null || p.req == null) continue;
                putExposure(p, p.req);
                p.session.setRepeatingRequest(p.req.build(), null, camHandler);
            } catch (Exception e) {
                Log.w(TAG, p.name + ": exposure failed", e);
            }
        }
        Log.i(TAG, "exposure " + (evTenths / 10f) + " EV, AE lock " + aeLock);
        updateStatus();
    }

    /** One camera -> encoder -> TCP port chain. */
    private final class Pipe {
        final String name;
        final int port;
        int facing = CameraMetadata.LENS_FACING_BACK;
        int w = 1920, h = 1080, bitrate = 12_000_000;
        volatile MediaCodec encoder;
        Surface surface;
        HandlerThread encThread;
        CameraDevice device;
        CameraCaptureSession session;
        CaptureRequest.Builder req;
        ServerSocket server;
        volatile Client client;
        volatile byte[] config;      // SPS/PPS
        boolean wantCamera;          // camera thread only
        int gen;                     // camera thread only; invalidates stale callbacks
        Pipe(String name, int port) { this.name = name; this.port = port; }
    }

    /** One connected PC. Frames go through a bounded queue on a writer thread. */
    private final class Client {
        final Socket sock;
        final OutputStream os;
        final LinkedBlockingQueue<byte[]> q = new LinkedBlockingQueue<>();
        volatile boolean closed;
        volatile boolean dropping = true;   // wait for a keyframe first
        Client(Socket s) throws IOException { sock = s; os = s.getOutputStream(); }
        void close() {
            closed = true;
            try { sock.close(); } catch (Exception ignored) {}
        }
    }

    @Override public IBinder onBind(Intent i) { return null; }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        startAsForeground();
        if (started) return START_STICKY;      // already streaming
        if (intent != null) {
            main.w = intent.getIntExtra("w", main.w);
            main.h = intent.getIntExtra("h", main.h);
            main.bitrate = intent.getIntExtra("bitrate", main.bitrate);
            frameRate = intent.getIntExtra("fps", frameRate);
            second.w = intent.getIntExtra("w2", 1280);
            second.h = intent.getIntExtra("h2", 720);
            second.bitrate = intent.getIntExtra("bitrate2", 6_000_000);
            if (intent.getIntExtra("front", 0) == 1) {
                main.facing = CameraMetadata.LENS_FACING_FRONT;
            }
        }
        if (checkSelfPermission(android.Manifest.permission.CAMERA)
                != PackageManager.PERMISSION_GRANTED) {
            Log.e(TAG, "no camera permission in service");
            status1 = "Camera permission missing";
            stopSelf();
            return START_NOT_STICKY;
        }
        started = true;
        alive = true;
        instance = this;
        torch = intent != null && intent.getIntExtra("torch", 0) == 1;
        try {
            PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "owncam:wl");
            wakeLock.acquire();
            acquireWifiLock();

            camThread = new HandlerThread("owncam-cam");
            camThread.start();
            camHandler = new Handler(camThread.getLooper());
            cameraManager = (CameraManager) getSystemService(Context.CAMERA_SERVICE);

            createEncoder(main);
            startServer(main);
            startServer(second);
            startDiscovery();
            camHandler.post(() -> openCam(main));
            updateStatus();
        } catch (Exception e) {
            Log.e(TAG, "startup failed", e);
            status1 = "Startup failed: " + e.getMessage();
            stopSelf();
        }
        return START_STICKY;
    }

    /** Keeps the Wi-Fi radio out of power-save: big win for latency/jitter. */
    private void acquireWifiLock() {
        try {
            WifiManager wm = (WifiManager) getApplicationContext()
                    .getSystemService(Context.WIFI_SERVICE);
            int mode = Build.VERSION.SDK_INT >= 29
                    ? WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                    : WifiManager.WIFI_MODE_FULL_HIGH_PERF;
            wifiLock = wm.createWifiLock(mode, "owncam:wifi");
            wifiLock.acquire();
        } catch (Exception e) {
            Log.w(TAG, "wifi lock unavailable", e);
        }
    }

    private void startAsForeground() {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        Notification.Builder b;
        if (Build.VERSION.SDK_INT >= 26) {
            NotificationChannel ch = new NotificationChannel(
                    CH, "OwnCam", NotificationManager.IMPORTANCE_LOW);
            nm.createNotificationChannel(ch);
            b = new Notification.Builder(this, CH);
        } else {
            b = new Notification.Builder(this);
        }
        Notification n = b.setContentTitle("OwnCam")
                .setContentText("Streaming camera to PC")
                .setSmallIcon(android.R.drawable.presence_video_online)
                .setOngoing(true)
                .build();
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(1, n, android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_CAMERA);
        } else {
            startForeground(1, n);
        }
    }

    // ------------------------------------------------------------ encoder

    private void createEncoder(final Pipe p) throws IOException {
        MediaFormat fmt = MediaFormat.createVideoFormat(
                MediaFormat.MIMETYPE_VIDEO_AVC, p.w, p.h);
        fmt.setInteger(MediaFormat.KEY_COLOR_FORMAT,
                MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        fmt.setInteger(MediaFormat.KEY_BIT_RATE, p.bitrate);
        fmt.setInteger(MediaFormat.KEY_FRAME_RATE, frameRate);
        fmt.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);
        fmt.setInteger(MediaFormat.KEY_BITRATE_MODE,
                MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_VBR);
        // NOTE: no KEY_LOW_LATENCY / KEY_PRIORITY - the MediaTek encoder rejects them.

        MediaCodec enc = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
        try {
            enc.configure(fmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        } catch (Exception first) {
            Log.w(TAG, p.name + ": configure " + p.w + "x" + p.h + " failed, retry 1280x720", first);
            p.w = 1280; p.h = 720;
            fmt.setInteger(MediaFormat.KEY_WIDTH, p.w);
            fmt.setInteger(MediaFormat.KEY_HEIGHT, p.h);
            enc.reset();
            enc.configure(fmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        }
        p.surface = enc.createInputSurface();
        // Callbacks run on their own thread (never the main thread).
        p.encThread = new HandlerThread("owncam-enc-" + p.name);
        p.encThread.start();
        enc.setCallback(new MediaCodec.Callback() {
            @Override public void onInputBufferAvailable(MediaCodec c, int i) {}
            @Override public void onOutputBufferAvailable(MediaCodec c, int index,
                                                          MediaCodec.BufferInfo info) {
                try {
                    ByteBuffer buf = c.getOutputBuffer(index);
                    if (buf != null && info.size > 0) {
                        buf.position(info.offset);
                        buf.limit(info.offset + info.size);
                        byte[] data = new byte[info.size];
                        buf.get(data);
                        onEncoded(p, data,
                                (info.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0,
                                (info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0);
                    }
                    c.releaseOutputBuffer(index, false);
                } catch (Exception ignored) {}
            }
            @Override public void onError(MediaCodec c, MediaCodec.CodecException e) {
                Log.e(TAG, p.name + ": encoder error", e);
            }
            @Override public void onOutputFormatChanged(MediaCodec c, MediaFormat f) {}
        }, new Handler(p.encThread.getLooper()));
        enc.start();
        p.encoder = enc;
        Log.i(TAG, p.name + ": encoder started " + p.w + "x" + p.h + " @" + p.bitrate);
    }

    private void releaseEncoder(Pipe p) {
        MediaCodec enc = p.encoder;
        p.encoder = null;
        p.config = null;
        try { if (enc != null) { enc.stop(); enc.release(); } } catch (Exception ignored) {}
        try { if (p.surface != null) p.surface.release(); } catch (Exception ignored) {}
        p.surface = null;
        try { if (p.encThread != null) p.encThread.quitSafely(); } catch (Exception ignored) {}
        p.encThread = null;
    }

    /** Encoder thread. Queues a frame for the client, dropping backlog if it lags. */
    private void onEncoded(Pipe p, byte[] data, boolean key, boolean config) {
        if (config) { p.config = data; return; }
        Client c = p.client;
        if (c == null || c.closed) return;
        if (c.dropping) {
            if (!key) return;                       // resume only on a keyframe
            c.dropping = false;
            byte[] cfg = p.config;
            if (cfg != null) c.q.offer(cfg);
        } else if (c.q.size() >= MAX_QUEUE) {
            c.q.clear();                            // network is behind: drop it all
            c.dropping = true;
            requestKeyFrame(p);
            return;
        }
        c.q.offer(data);
    }

    private void requestKeyFrame(Pipe p) {
        try {
            MediaCodec enc = p.encoder;
            if (enc == null) return;
            android.os.Bundle b = new android.os.Bundle();
            b.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0);
            enc.setParameters(b);
        } catch (Exception ignored) {}
    }

    // ------------------------------------------------------------ network

    private void startServer(final Pipe p) {
        Thread t = new Thread(() -> {
            try {
                ServerSocket ss = new ServerSocket();
                ss.setReuseAddress(true);
                ss.bind(new InetSocketAddress(p.port));      // all interfaces
                p.server = ss;
                while (running) {
                    Socket s = ss.accept();
                    try {
                        s.setTcpNoDelay(true);
                        s.setSendBufferSize(256 * 1024);
                        final Client c = new Client(s);
                        Client old = p.client;
                        p.client = c;
                        if (old != null) old.close();
                        startWriter(p, c);
                        startControlReader(p, c);
                        Log.i(TAG, p.name + ": client connected " + s.getRemoteSocketAddress());
                        if (p == second) camHandler.post(this::startSecond);
                        else requestKeyFrame(p);
                        updateStatus();
                    } catch (IOException e) {
                        try { s.close(); } catch (Exception ignored) {}
                    }
                }
            } catch (IOException e) {
                if (running) Log.e(TAG, p.name + ": server socket ended", e);
            }
        }, "owncam-net-" + p.name);
        t.setDaemon(true);
        t.start();
    }

    private void startWriter(final Pipe p, final Client c) {
        Thread t = new Thread(() -> {
            try {
                while (running && !c.closed) {
                    byte[] d = c.q.poll(500, TimeUnit.MILLISECONDS);
                    if (d != null) c.os.write(d);
                }
            } catch (Exception ignored) {
            } finally {
                clientGone(p, c);
            }
        }, "owncam-wr-" + p.name);
        t.setDaemon(true);
        t.start();
    }

    /** Commands from the PC: 'F' front, 'B' back, 'K' keyframe, 'T'/'t' torch,
     *  'E'+byte exposure (tenths of EV), 'X'/'x' AE lock on/off. */
    private void startControlReader(final Pipe p, final Client c) {
        Thread t = new Thread(() -> {
            try {
                InputStream in = c.sock.getInputStream();
                int b;
                while (running && (b = in.read()) != -1) {
                    if (b == 'K') requestKeyFrame(p);
                    else if (b == 'T') setTorch(true);
                    else if (b == 't') setTorch(false);
                    else if (b == 'E') {
                        int v = in.read();
                        if (v == -1) break;
                        setExposure((byte) v);              // signed tenths of an EV
                    }
                    else if (b == 'X') setAeLock(true);
                    else if (b == 'x') setAeLock(false);
                    else if (p == main && b == 'F') switchCamera(CameraMetadata.LENS_FACING_FRONT);
                    else if (p == main && b == 'B') switchCamera(CameraMetadata.LENS_FACING_BACK);
                }
            } catch (IOException ignored) {
            } finally {
                clientGone(p, c);
            }
        }, "owncam-ctrl-" + p.name);
        t.setDaemon(true);
        t.start();
    }

    private void clientGone(Pipe p, Client c) {
        c.close();
        boolean wasCurrent;
        synchronized (p) {
            wasCurrent = p.client == c;
            if (wasCurrent) p.client = null;
        }
        if (wasCurrent) {
            Log.i(TAG, p.name + ": client disconnected");
            if (p == second && camHandler != null) camHandler.post(this::stopSecond);
            updateStatus();
        }
    }

    /** Answers "OWNCAM?" UDP broadcasts so the PC can find the phone's IP. */
    private void startDiscovery() {
        Thread t = new Thread(() -> {
            try {
                DatagramSocket ds = new DatagramSocket(null);
                ds.setReuseAddress(true);
                ds.bind(new InetSocketAddress(DISCOVERY_PORT));
                discoverySocket = ds;
                byte[] buf = new byte[64];
                while (running) {
                    DatagramPacket pkt = new DatagramPacket(buf, buf.length);
                    ds.receive(pkt);
                    String msg = new String(pkt.getData(), 0, pkt.getLength(), "UTF-8");
                    if (msg.startsWith("OWNCAM?")) {
                        byte[] r = ("OWNCAM!" + Build.MODEL).getBytes("UTF-8");
                        ds.send(new DatagramPacket(r, r.length,
                                pkt.getAddress(), pkt.getPort()));
                    }
                }
            } catch (Exception e) {
                if (running) Log.w(TAG, "discovery ended", e);
            }
        }, "owncam-discovery");
        t.setDaemon(true);
        t.start();
    }

    // ------------------------------------------------------------ camera
    // Everything below runs on the camera thread.

    private static int opposite(int facing) {
        return facing == CameraMetadata.LENS_FACING_BACK
                ? CameraMetadata.LENS_FACING_FRONT : CameraMetadata.LENS_FACING_BACK;
    }

    private static String facingName(int facing) {
        return facing == CameraMetadata.LENS_FACING_FRONT ? "Front" : "Back";
    }

    private String pickCameraId(int facing) throws CameraAccessException {
        for (String id : cameraManager.getCameraIdList()) {
            Integer f = cameraManager.getCameraCharacteristics(id)
                    .get(CameraCharacteristics.LENS_FACING);
            if (f != null && f == facing) return id;
        }
        return null;
    }

    @android.annotation.SuppressLint("MissingPermission")
    private void openCam(final Pipe p) {
        p.wantCamera = true;
        final int gen = ++p.gen;
        try {
            String id = pickCameraId(p.facing);
            if (id == null) { camLost(p, gen, "no " + facingName(p.facing) + " camera"); return; }
            cameraManager.openCamera(id, new CameraDevice.StateCallback() {
                @Override public void onOpened(CameraDevice d) {
                    if (gen != p.gen || !p.wantCamera) { d.close(); return; }
                    p.device = d;
                    createSession(p, gen);
                }
                @Override public void onDisconnected(CameraDevice d) {
                    d.close(); camLost(p, gen, "taken by another app or screen locked");
                }
                @Override public void onError(CameraDevice d, int error) {
                    d.close(); camLost(p, gen, "camera error " + error);
                }
            }, camHandler);
        } catch (Exception e) {
            camLost(p, gen, String.valueOf(e.getMessage()));
        }
    }

    private void createSession(final Pipe p, final int gen) {
        try {
            final CaptureRequest.Builder req =
                    p.device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);
            req.addTarget(p.surface);
            req.set(CaptureRequest.CONTROL_AF_MODE,
                    CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_VIDEO);
            if (torch && hasFlash(p)) {
                req.set(CaptureRequest.FLASH_MODE, CaptureRequest.FLASH_MODE_TORCH);
            }
            putExposure(p, req);
            p.req = req;
            p.device.createCaptureSession(
                    Collections.singletonList(p.surface),
                    new CameraCaptureSession.StateCallback() {
                        @Override public void onConfigured(CameraCaptureSession s) {
                            if (gen != p.gen) { return; }
                            p.session = s;
                            try {
                                s.setRepeatingRequest(req.build(), null, camHandler);
                                Log.i(TAG, p.name + ": streaming " + facingName(p.facing));
                                requestKeyFrame(p);
                                updateStatus();
                            } catch (Exception e) {
                                camLost(p, gen, "start failed");
                            }
                        }
                        @Override public void onConfigureFailed(CameraCaptureSession s) {
                            camLost(p, gen, "camera configure failed");
                        }
                    }, camHandler);
        } catch (Exception e) {
            camLost(p, gen, String.valueOf(e.getMessage()));
        }
    }

    private void closeCam(Pipe p) {
        p.wantCamera = false;
        p.gen++;
        try { if (p.session != null) p.session.close(); } catch (Exception ignored) {}
        try { if (p.device != null) p.device.close(); } catch (Exception ignored) {}
        p.session = null;
        p.device = null;
    }

    /** A camera failed or was taken away. */
    private void camLost(final Pipe p, final int gen, String why) {
        if (gen != p.gen) return;                    // stale callback
        Log.e(TAG, p.name + ": camera lost: " + why);
        try { if (p.device != null) p.device.close(); } catch (Exception ignored) {}
        p.device = null;
        p.session = null;
        if (p == second) {
            failDual("Second camera failed (" + why + ")");
            return;
        }
        if (second.wantCamera) {
            // Opening the second lens kicked the main one out.
            failDual("This phone cannot run front + back at the same time");
        }
        status1 = "Camera unavailable (" + why + ") - retrying. Keep the phone unlocked.";
        camHandler.postDelayed(() -> {
            if (running && gen == p.gen) openCam(p);
        }, 1500);
    }

    private void failDual(String msg) {
        Log.e(TAG, "dual: " + msg);
        closeCam(second);
        releaseEncoder(second);
        Client c = second.client;
        if (c != null) c.close();
        status2 = msg;
    }

    private void startSecond() {
        if (!running) return;
        if (second.wantCamera) { requestKeyFrame(second); return; }
        try {
            second.facing = opposite(main.facing);
            String a = pickCameraId(main.facing), b = pickCameraId(second.facing);
            if (a == null || b == null || a.equals(b)) {
                failDual("Phone has no second camera"); return;
            }
            if (Build.VERSION.SDK_INT >= 30) {
                boolean advertised = false;
                for (Set<String> set : cameraManager.getConcurrentCameraIds()) {
                    if (set.contains(a) && set.contains(b)) advertised = true;
                }
                Log.i(TAG, "dual: concurrent " + a + "+" + b + " advertised=" + advertised);
            }
            if (second.encoder == null) createEncoder(second);
            status2 = "Starting " + facingName(second.facing) + " camera...";
            openCam(second);
        } catch (Exception e) {
            failDual("Second camera failed (" + e.getMessage() + ")");
        }
    }

    private void stopSecond() {
        if (second.client != null) return;           // a new PC already reconnected
        boolean was = second.wantCamera;
        closeCam(second);
        releaseEncoder(second);
        if (was) status2 = "";
    }

    /** Switch the main lens. In dual mode the two lenses swap. */
    private void switchCamera(final int facing) {
        if (camHandler == null) return;
        camHandler.post(() -> {
            if (facing == main.facing) return;
            final boolean dual = second.wantCamera;
            closeCam(main);
            if (dual) closeCam(second);
            main.facing = facing;
            second.facing = opposite(facing);
            camHandler.postDelayed(() -> {
                if (!running) return;
                openCam(main);
                if (dual) openCam(second);
            }, 200);
            Log.i(TAG, "switched main camera to " + facingName(facing));
        });
    }

    private void updateStatus() {
        status1 = facingName(main.facing) + " camera " + main.w + "x" + main.h
                + (main.client != null ? "  -  PC connected" : "  -  waiting for PC")
                + (torch ? "  -  FLASH ON" : "")
                + (evTenths != 0 ? String.format("  -  EV %+.1f", evTenths / 10f) : "")
                + (aeLock ? "  -  AE LOCKED" : "");
        if (second.client != null && second.session != null) {
            status2 = facingName(second.facing) + " camera " + second.w + "x" + second.h
                    + "  -  PC connected (dual)";
        }
    }

    @Override
    public void onDestroy() {
        running = false;
        alive = false;
        instance = null;
        torch = false;
        evTenths = 0;
        aeLock = false;
        status1 = "Stopped";
        status2 = "";
        for (Pipe p : new Pipe[]{main, second}) {
            try { if (p.session != null) p.session.close(); } catch (Exception ignored) {}
            try { if (p.device != null) p.device.close(); } catch (Exception ignored) {}
            Client c = p.client;
            if (c != null) c.close();
            try { if (p.server != null) p.server.close(); } catch (Exception ignored) {}
            releaseEncoder(p);
        }
        try { if (discoverySocket != null) discoverySocket.close(); } catch (Exception ignored) {}
        try { if (camThread != null) camThread.quitSafely(); } catch (Exception ignored) {}
        try { if (wifiLock != null && wifiLock.isHeld()) wifiLock.release(); } catch (Exception ignored) {}
        try { if (wakeLock != null && wakeLock.isHeld()) wakeLock.release(); } catch (Exception ignored) {}
        super.onDestroy();
    }
}
