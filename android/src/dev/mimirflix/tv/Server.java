package dev.mimirflix.tv;

import android.content.Context;

/**
 * Where mimir-tv is: the address built in (MIMIR_TV_URL in build.sh), or the one an older build's Server screen saved
 * on the TV, which wins over it.
 */
final class Server {
    private static final String PREFS = "server", KEY = "url";

    private Server() {
    }

    static String url(Context c) {
        String typed = c.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getString(KEY, "");
        String built = c.getString(R.string.mimir_tv_url);
        return (typed.isEmpty() ? built : typed).replaceAll("/+$", "");
    }
}
