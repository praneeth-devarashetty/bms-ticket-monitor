package com.bmsmonitor.companion;

import android.app.Activity;
import android.app.KeyguardManager;
import android.content.ActivityNotFoundException;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Bundle;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

/**
 * Single-activity companion for ntfy BookMyShow alerts.
 *
 * When launched via bmsmonitor://open?seat_url=...&fallback_url=... from an ntfy
 * notification button (including from the lock screen), ensures the keyguard is
 * dismissed and opens the exact seat layout in the BookMyShow app (com.bt.bms).
 * Falls back to the relevant showtimes page if the seat layout link is absent or
 * cannot be resolved, leaving seat selection and payment entirely to the user.
 */
public class OpenBookMyShowActivity extends Activity {

    private static final String BMS_PACKAGE = "com.bt.bms";
    private static final String DEFAULT_BMS_HOME = "https://in.bookmyshow.com/";

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        handleIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIntent(intent);
    }

    private void handleIntent(Intent intent) {
        if (intent != null && Intent.ACTION_VIEW.equals(intent.getAction()) && intent.getData() != null) {
            Uri data = intent.getData();
            if ("bmsmonitor".equalsIgnoreCase(data.getScheme()) && "open".equalsIgnoreCase(data.getHost())) {
                final String seatUrl = sanitizeUrl(data.getQueryParameter("seat_url"));
                final String fallbackUrl = sanitizeUrl(data.getQueryParameter("fallback_url"));
                dispatchAfterUnlock(seatUrl, fallbackUrl);
                return;
            }
        }
        renderStatusScreen();
    }

    private void dispatchAfterUnlock(final String seatUrl, final String fallbackUrl) {
        KeyguardManager km = (KeyguardManager) getSystemService(Context.KEYGUARD_SERVICE);
        if (km != null && km.isKeyguardLocked()) {
            km.requestDismissKeyguard(this, new KeyguardManager.KeyguardDismissCallback() {
                @Override
                public void onDismissSucceeded() {
                    openBookMyShowAndFinish(seatUrl, fallbackUrl);
                }

                @Override
                public void onDismissCancelled() {
                    finish();
                }

                @Override
                public void onDismissError() {
                    openBookMyShowAndFinish(seatUrl, fallbackUrl);
                }
            });
        } else {
            openBookMyShowAndFinish(seatUrl, fallbackUrl);
        }
    }

    private void openBookMyShowAndFinish(String seatUrl, String fallbackUrl) {
        boolean launched = false;

        // 1. Prefer exact seat layout directly in the BookMyShow app
        if (seatUrl != null) {
            launched = tryOpenUrl(seatUrl, true);
        }

        // 2. Fallback to relevant showtimes page in the BookMyShow app
        if (!launched && fallbackUrl != null) {
            launched = tryOpenUrl(fallbackUrl, true);
        }

        // 3. If BookMyShow app isn't installed or couldn't resolve, open in browser
        if (!launched && seatUrl != null) {
            launched = tryOpenUrl(seatUrl, false);
        }
        if (!launched && fallbackUrl != null) {
            launched = tryOpenUrl(fallbackUrl, false);
        }
        if (!launched) {
            launched = tryOpenUrl(DEFAULT_BMS_HOME, true) || tryOpenUrl(DEFAULT_BMS_HOME, false);
        }

        if (!launched) {
            Toast.makeText(this, "Could not open BookMyShow link.", Toast.LENGTH_LONG).show();
        }
        finish();
    }

    private boolean tryOpenUrl(String url, boolean targetBmsApp) {
        try {
            Intent viewIntent = new Intent(Intent.ACTION_VIEW, Uri.parse(url));
            viewIntent.addCategory(Intent.CATEGORY_BROWSABLE);
            viewIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
            if (targetBmsApp) {
                viewIntent.setPackage(BMS_PACKAGE);
                if (viewIntent.resolveActivity(getPackageManager()) == null) {
                    return false;
                }
            }
            startActivity(viewIntent);
            return true;
        } catch (ActivityNotFoundException | SecurityException e) {
            return false;
        }
    }

    private String sanitizeUrl(String raw) {
        if (raw == null) {
            return null;
        }
        String trimmed = raw.trim();
        if (trimmed.isEmpty()) {
            return null;
        }
        Uri uri = Uri.parse(trimmed);
        String scheme = uri.getScheme();
        if (scheme == null || (!"https".equalsIgnoreCase(scheme) && !"http".equalsIgnoreCase(scheme))) {
            return null;
        }
        return trimmed;
    }

    private boolean isBmsInstalled() {
        try {
            getPackageManager().getPackageInfo(BMS_PACKAGE, 0);
            return true;
        } catch (PackageManager.NameNotFoundException e) {
            return false;
        }
    }

    private void renderStatusScreen() {
        int pad = dp(22);
        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(Color.parseColor("#0F1117"));

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(pad, dp(42), pad, pad);

        TextView title = new TextView(this);
        title.setText("BMS Alert Opener");
        title.setTextColor(Color.parseColor("#EEF1F7"));
        title.setTextSize(22f);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        root.addView(title);

        TextView subtitle = new TextView(this);
        subtitle.setText("Companion for BookMyShow Ticket Monitor + ntfy");
        subtitle.setTextColor(Color.parseColor("#98A2B3"));
        subtitle.setTextSize(14f);
        subtitle.setPadding(0, dp(4), 0, dp(20));
        root.addView(subtitle);

        boolean bmsPresent = isBmsInstalled();
        TextView statusCard = new TextView(this);
        statusCard.setText(
                "BookMyShow App (" + BMS_PACKAGE + "): "
                        + (bmsPresent ? "INSTALLED" : "NOT DETECTED (will open in browser)")
                        + "\nDeep-Link Handler: bmsmonitor://open"
                        + "\nDelivery: Uses existing ntfy app over mobile data"
                        + "\nLock Screen: Prompts unlock, then opens exact seat layout"
        );
        statusCard.setTextColor(bmsPresent ? Color.parseColor("#6EE7B7") : Color.parseColor("#FCD34D"));
        statusCard.setBackgroundColor(Color.parseColor("#171A23"));
        statusCard.setPadding(dp(16), dp(14), dp(16), dp(14));
        statusCard.setTextSize(13.5f);
        root.addView(statusCard);

        TextView instructions = new TextView(this);
        instructions.setText(
                "\nHow it works:\n"
                        + "1. Keep the ntfy app subscribed to your monitor topic.\n"
                        + "2. When a ticket alert arrives, tap \"Open in BookMyShow\".\n"
                        + "3. Unlock your phone — this companion hands off directly to the "
                        + "exact seat layout (or showtimes page fallback) in BookMyShow.\n"
                        + "4. Select your seats and pay in BookMyShow as usual."
        );
        instructions.setTextColor(Color.parseColor("#D1D5DB"));
        instructions.setTextSize(14f);
        instructions.setPadding(0, dp(12), 0, dp(24));
        root.addView(instructions);

        Button testBtn = new Button(this);
        testBtn.setText("Test Open BookMyShow");
        testBtn.setTextColor(Color.WHITE);
        testBtn.setBackgroundColor(Color.parseColor("#E11D48"));
        testBtn.setGravity(Gravity.CENTER);
        testBtn.setPadding(dp(16), dp(12), dp(16), dp(12));
        testBtn.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                openBookMyShowAndFinish(null, DEFAULT_BMS_HOME);
            }
        });
        root.addView(testBtn);

        scroll.addView(root);
        setContentView(scroll);
    }

    private int dp(int value) {
        float density = getResources().getDisplayMetrics().density;
        return Math.round(value * density);
    }
}
