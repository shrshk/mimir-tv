package dev.mimirflix.tv;

import android.app.Activity;
import android.graphics.Bitmap;
import android.net.Uri;
import android.os.Bundle;
import android.text.TextUtils;
import android.util.Log;
import android.view.KeyEvent;
import android.view.View;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;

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

    /**
     * Tell the app it is on a TV: its saved tvShell value (Exact keeps a persisted state as JSON under
     * "exact.state.<name>"), set once, then a reload so the app starts with it. A Fire TV's browser reports a pointer,
     * so the app can't tell by itself. (A /tv route did this before and left an empty page over Home.)
     */
    private static final String TV_JS = "try { if (localStorage.getItem('exact.state.tvShell') !== 'true') {"
            + " localStorage.setItem('exact.state.tvShell', 'true'); location.reload(); } } catch (e) {}";

    private WebView web;
    private String base;
    private String remoteJs;
    private boolean failed;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        base = getString(R.string.mimir_tv_app_url).replaceAll("/+$", "");
        remoteJs = raw(R.raw.remote);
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
                if (failed) return;
                view.evaluateJavascript(TV_JS, null);
                view.evaluateJavascript(RESUME_JS, null);
                view.evaluateJavascript(remoteJs, null);
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (!request.isForMainFrame()) return;
                Log.w("MimirTV", "page failed: " + error.getErrorCode() + " " + error.getDescription());
                showError(String.valueOf(error.getDescription()));
            }
        });
        // A video with no poster of its own gets the WebView's grey play button until it plays: a clear one instead
        // (remote.js shows a spinner while it loads).
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public Bitmap getDefaultVideoPoster() {
                return Bitmap.createBitmap(1, 1, Bitmap.Config.ARGB_8888);
            }
        });
        setContentView(web);
        hideBars();
        web.requestFocus();
        if (base.isEmpty()) showError("This build has no address: build it with MIMIR_TV_APP_URL.");
        else web.loadUrl(base + "/");
    }

    /** res/raw/remote.js: arrows that move focus everywhere, and the player's keys. */
    private String raw(int id) {
        try (InputStream in = getResources().openRawResource(id)) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buf = new byte[8192];
            for (int n; (n = in.read(buf)) > 0; ) out.write(buf, 0, n);
            return out.toString("UTF-8");
        } catch (IOException e) {
            Log.w("MimirTV", "remote.js not read: " + e);
            return "";
        }
    }

    /** The remote's media keys, as the page names them (remote.js plays and skips with them); null for other keys. */
    private static String media(int code) {
        switch (code) {
            case KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE: return "MediaPlayPause";
            case KeyEvent.KEYCODE_MEDIA_PLAY: return "MediaPlay";
            case KeyEvent.KEYCODE_MEDIA_PAUSE: return "MediaPause";
            case KeyEvent.KEYCODE_MEDIA_FAST_FORWARD: return "MediaFastForward";
            case KeyEvent.KEYCODE_MEDIA_REWIND: return "MediaRewind";
            default: return null;
        }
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
            web.loadUrl(base + "/");
            return true;
        }
        // The WebView doesn't hand media keys to the page: they go to the player here (held, they skip again).
        String key = media(e.getKeyCode());
        if (key != null && !failed) {
            if (e.getAction() == KeyEvent.ACTION_DOWN) {
                web.evaluateJavascript("window.__mimirMedia && window.__mimirMedia('" + key + "')", null);
            }
            return true;
        }
        return super.dispatchKeyEvent(e);
    }

    @Override
    public void onBackPressed() {
        if (failed) {
            finish();
            return;
        }
        // The page first (remote.js): with the player's time bar up, Back closes the bar, not the player.
        web.evaluateJavascript("!!(window.__mimirBack && window.__mimirBack())", taken -> {
            if (!"true".equals(taken)) back();
        });
    }

    // A tab's own first page: Back from it goes Home, as a TV app's does.
    private static final java.util.Set<String> TABS = java.util.Set.of("\"/live\"", "\"/search\"", "\"/list\"");

    private void back() {
        // Home closes the app, to the TV's home screen, whatever was opened before it: Back walked the whole history
        // first, so at Home it went to the last title seen, and again and again (2026-12-09).
        web.evaluateJavascript("location.pathname", path -> {
            if ("\"/\"".equals(path)) finish();
            else if (TABS.contains(path)) web.loadUrl(base + "/");
            else if (web.canGoBack()) web.goBack();
            else web.loadUrl(base + "/"); // a page opened with nothing behind it (a phone's Play on TV)
        });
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
