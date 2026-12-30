package com.owncam;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.NetworkInterface;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/**
 * Launcher screen: asks for CAMERA once, starts the foreground StreamService,
 * and shows the phone's IP address (home Wi-Fi or hotspot) to type on the PC,
 * plus live streaming status.
 */
public class CameraStreamActivity extends Activity {

    private final Handler ui = new Handler(Looper.getMainLooper());
    private TextView ipView, hintView, statusView;
    private Button flashBtn;

    private final Runnable refresh = new Runnable() {
        @Override public void run() {
            updateScreen();
            ui.postDelayed(this, 1000);
        }
    };

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        // Keep the screen on and show over the lock screen: ColorOS disables the
        // camera "by policy" when the device is locked / screen off.
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        if (Build.VERSION.SDK_INT >= 27) {
            setShowWhenLocked(true);
            setTurnScreenOn(true);
        } else {
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED
                    | WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON);
        }
        buildUi();

        if (checkSelfPermission(Manifest.permission.CAMERA)
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, 1);
        } else {
            launchService();
        }
    }

    private TextView label(String text, float sp, int color, boolean bold) {
        TextView tv = new TextView(this);
        tv.setText(text);
        tv.setTextSize(sp);
        tv.setTextColor(color);
        tv.setGravity(Gravity.CENTER_HORIZONTAL);
        if (bold) tv.setTypeface(Typeface.MONOSPACE, Typeface.BOLD);
        tv.setPadding(0, 8, 0, 8);
        return tv;
    }

    private void buildUi() {
        LinearLayout col = new LinearLayout(this);
        col.setOrientation(LinearLayout.VERTICAL);
        col.setGravity(Gravity.CENTER_HORIZONTAL);
        col.setBackgroundColor(Color.BLACK);
        col.setPadding(40, 24, 40, 24);

        col.addView(label("OwnCam", 20, Color.WHITE, true));
        col.addView(label("Type this IP on your PC:", 14, Color.LTGRAY, false));
        ipView = label("...", 34, Color.rgb(60, 230, 120), true);
        col.addView(ipView);
        hintView = label("", 12, Color.GRAY, false);
        col.addView(hintView);
        statusView = label("", 14, Color.rgb(120, 190, 255), false);
        col.addView(statusView);

        flashBtn = new Button(this);
        flashBtn.setText("Flash: OFF");
        flashBtn.setOnClickListener(v -> {
            StreamService.setTorch(!StreamService.torch);
            updateScreen();
        });
        LinearLayout.LayoutParams flp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        flp.topMargin = 12;
        col.addView(flashBtn, flp);

        Button stop = new Button(this);
        stop.setText("Stop streaming & exit");
        stop.setOnClickListener(v -> {
            stopService(new Intent(this, StreamService.class));
            finish();
        });
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        lp.topMargin = 16;
        col.addView(stop, lp);

        ScrollView sv = new ScrollView(this);
        sv.setBackgroundColor(Color.BLACK);
        sv.setFillViewport(true);
        sv.addView(col);
        setContentView(sv);
    }

    /** IPv4 addresses the PC can reach: Wi-Fi, hotspot, USB tethering. */
    private static List<String[]> localAddresses() {
        List<String[]> out = new ArrayList<>();
        try {
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                String n = ni.getName().toLowerCase();
                if (!ni.isUp() || ni.isLoopback()) continue;
                // skip mobile-data / VPN / internal interfaces
                if (n.contains("ccmni") || n.contains("rmnet") || n.contains("clat")
                        || n.startsWith("v4-") || n.startsWith("tun") || n.startsWith("dummy")
                        || n.startsWith("p2p")) continue;
                for (InetAddress a : Collections.list(ni.getInetAddresses())) {
                    if (!(a instanceof Inet4Address) || a.isLoopbackAddress()) continue;
                    String kind;
                    if (n.equals("wlan0")) kind = "Wi-Fi";
                    else if (n.startsWith("ap") || n.startsWith("swlan") || n.startsWith("softap")
                            || n.startsWith("wlan")) kind = "Hotspot";
                    else if (n.startsWith("rndis") || n.startsWith("usb")) kind = "USB tether";
                    else kind = n;
                    out.add(new String[]{kind, a.getHostAddress()});
                }
            }
        } catch (Exception ignored) {}
        return out;
    }

    private void updateScreen() {
        List<String[]> addrs = localAddresses();
        if (addrs.isEmpty()) {
            ipView.setText("no network");
            hintView.setText("Connect the phone to Wi-Fi - or turn on the phone's Hotspot and "
                    + "connect the PC to it. The IP will appear here.\n"
                    + "(USB cable also works: run owncam and type  usb)");
        } else {
            StringBuilder sb = new StringBuilder();
            for (String[] a : addrs) {
                if (sb.length() > 0) sb.append('\n');
                sb.append(a[1]);
                if (addrs.size() > 1) sb.append("  (").append(a[0]).append(')');
            }
            ipView.setText(sb.toString());
            String kind = addrs.get(0)[0];
            hintView.setText("PC:  run owncam  and type the IP above  (connected via " + kind + ")\n"
                    + "PC and phone must be on the same Wi-Fi, or the PC joined to this phone's Hotspot.");
        }
        String s = StreamService.status1;
        String s2 = StreamService.status2;
        if (s2 != null && s2.length() > 0) s = s + "\n" + s2;
        statusView.setText(s);
        flashBtn.setText(StreamService.torch ? "Flash: ON" : "Flash: OFF");
    }

    @Override protected void onResume() { super.onResume(); ui.post(refresh); }
    @Override protected void onPause() { super.onPause(); ui.removeCallbacks(refresh); }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
    }

    @Override
    public void onRequestPermissionsResult(int req, String[] perms, int[] results) {
        if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) {
            launchService();
        } else {
            finish();
        }
    }

    private void launchService() {
        Intent i = new Intent(this, StreamService.class);
        i.putExtras(getIntent());                 // pass w/h/bitrate/fps if given
        if (Build.VERSION.SDK_INT >= 26) {
            startForegroundService(i);
        } else {
            startService(i);
        }
    }
}
