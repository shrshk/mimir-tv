package dev.mimirflix.tv;

import android.app.Activity;
import android.net.Uri;
import android.os.Bundle;
import android.text.TextUtils;
import android.util.Log;
import android.view.KeyEvent;
import android.view.View;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

/**
 * mimir tv on the TV: a full-screen WebView on the mimir tv app's web build (app/, the same app as the phone's; it
 * reads "no pointer" and draws its TV layout for the remote). Both TVs are 32-bit ARM, which the Exact Android build
 * doesn't support (2026-12-07), so the app runs here as a web page. Only that address opens; BACK goes back a page
 * and goes Home when there is no page behind (closing the app at Home).
 */
public class MainActivity extends Activity {
    /**
     * Start where the title was left. In this browser the app's jump lands and is then undone: the video is at the
     * saved spot when its metadata loads, then seeks back to 0 twice before it plays (2026-12-07, Sony and Fire TV).
     * So, for a mimir-tv video (/api/jf/play/<id>): ask mimir-tv where it was left once the metadata loads, and jump
     * there on the first time update near the start, once.
     */
    private static final String RESUME_JS = "if (!window.__mimirResume) { window.__mimirResume = 1;"
            + " document.addEventListener('loadedmetadata', function (e) { var v = e.target;"
            + " var m = /\\/api\\/jf\\/play\\/([0-9a-f]{32})/.exec(v.currentSrc || v.src || ''); v.__mimirStart = 0;"
            + " if (!m) return;"
            + " fetch('/api/jf/resume/' + m[1]).then(function (r) { return r.json(); }).then(function (j) {"
            + " if (j.start > 30 && j.start < v.duration - 30) v.__mimirStart = j.start; }).catch(function () {}); }, true);"
            + " document.addEventListener('timeupdate', function (e) { var v = e.target;"
            + " if (v.__mimirStart && v.currentTime < 5) { var t = v.__mimirStart; v.__mimirStart = 0; v.currentTime = t; } }, true); }";

    private WebView web;
    private String base;
    private boolean failed;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        base = getString(R.string.mimir_tv_app_url).replaceAll("/+$", "");
        // Chrome's inspector over ADB (only a computer the TV trusts for debugging reaches it): to see why a video
        // does what it does on the TV.
        WebView.setWebContentsDebuggingEnabled(true);
        web = new WebView(this);
        web.setBackgroundColor(0xFF000000);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                // Same scheme, host and port only: a prefix match would also pass https://host:87330.
                Uri u = request.getUrl(), home = Uri.parse(base);
                return !(eq(u.getScheme(), home.getScheme()) && eq(u.getHost(), home.getHost())
                        && u.getPort() == home.getPort());
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                if (!failed) view.evaluateJavascript(RESUME_JS, null);
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (!request.isForMainFrame()) return;
                Log.w("MimirTV", "page failed: " + error.getErrorCode() + " " + error.getDescription());
                showError(String.valueOf(error.getDescription()));
            }
        });
        setContentView(web);
        hideBars();
        web.requestFocus();
        if (base.isEmpty()) showError("This build has no address: build it with MIMIR_TV_APP_URL.");
        else web.loadUrl(base + "/tv");  // the app takes /tv as "this is a TV", then shows Home
    }

    private static boolean eq(String a, String b) {
        return a != null && a.equalsIgnoreCase(b);
    }

    private void hideBars() {
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN
                | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY);
    }

    private void showError(String why) {
        String html = "<body style='background:#000;color:#fff;font-family:sans-serif;padding:8vw'>"
                + "<h2>mimir tv is not answering</h2>"
                + "<p style='color:#aaa'>" + TextUtils.htmlEncode(why) + "</p>"
                + "<p style='color:#777'>Is the Mac that runs it on? Press OK to try again, BACK to close.</p></body>";
        web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null);
        failed = true;
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        if (failed && !base.isEmpty() && e.getAction() == KeyEvent.ACTION_UP
                && (e.getKeyCode() == KeyEvent.KEYCODE_DPAD_CENTER || e.getKeyCode() == KeyEvent.KEYCODE_ENTER)) {
            failed = false;
            web.loadUrl(base + "/tv");
            return true;
        }
        return super.dispatchKeyEvent(e);
    }

    @Override
    public void onBackPressed() {
        if (failed) {
            finish();
        } else if (web.canGoBack()) {
            web.goBack();
        } else {
            // A page opened with nothing behind it (a phone's Play on TV): Back goes Home; at Home it closes.
            web.evaluateJavascript("location.pathname", path -> {
                if ("\"/\"".equals(path)) finish();
                else web.loadUrl(base + "/");
            });
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        hideBars();
        web.onResume();
    }

    @Override
    protected void onPause() {
        web.onPause();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        web.destroy();
        super.onDestroy();
    }
}
