package com.koi.kellyfin

import android.content.pm.ActivityInfo
import android.graphics.Color
import android.os.Bundle
import android.os.SystemClock
import android.view.View
import android.view.ViewGroup
import android.webkit.JavascriptInterface
import android.webkit.WebView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat

class MainActivity : TauriActivity() {
  private var lastBack = 0L
  /** Set by the player (src/native.ts) while a video plays: leaving the app or locking the screen keeps the sound. */
  @Volatile var keepPlaying = false

  override fun onCreate(savedInstanceState: Bundle?) {
    enableEdgeToEdge()
    super.onCreate(savedInstanceState)
    // Edge-to-edge ignores adjustResize, so the keyboard would cover inputs: keep the WebView between
    // the status bar and the keyboard / navigation bar ourselves, in the app's background colour.
    val content = findViewById<View>(android.R.id.content)
    content.setBackgroundColor(Color.parseColor("#0b0d12"))
    ViewCompat.setOnApplyWindowInsetsListener(content) { v, insets ->
      val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
      val ime = insets.getInsets(WindowInsetsCompat.Type.ime()).bottom
      v.setPadding(0, bars.top, 0, maxOf(ime, bars.bottom))
      insets
    }
    // Back goes back through the app's pages; on the first page it asks for a second back within 2 s.
    onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
      override fun handleOnBackPressed() {
        val web = findWebView(content)
        if (web != null && web.canGoBack()) {
          web.goBack()
          return
        }
        val now = SystemClock.elapsedRealtime()
        if (now - lastBack < 2000) {
          moveTaskToBack(true)
        } else {
          lastBack = now
          Toast.makeText(this@MainActivity, "Swipe back again to exit", Toast.LENGTH_SHORT).show()
        }
      }
    })
  }

  override fun onPause() {
    super.onPause()
    // WryActivity pauses the WebView, which stops its media: undo that while something plays.
    if (keepPlaying) findWebView(findViewById(android.R.id.content))?.onResume()
  }

  // Device controls for the player (src/native.ts): fullscreen, background playback.
  override fun onWebViewCreate(webView: WebView) {
    super.onWebViewCreate(webView)
    webView.addJavascriptInterface(NativeBridge(this), "KellyfinNative")
  }

  private fun findWebView(v: View): WebView? {
    if (v is WebView) return v
    if (v is ViewGroup) for (i in 0 until v.childCount) findWebView(v.getChildAt(i))?.let { return it }
    return null
  }
}

/** Called from JavaScript on a binder thread: window changes hop to the UI thread. */
class NativeBridge(private val activity: MainActivity) {
  @JavascriptInterface
  fun setPlaying(on: Boolean) {
    activity.keepPlaying = on
  }

  /** Picture-in-picture: the WebView has no PiP web API, so the player (src/native.ts) asks natively. */
  @JavascriptInterface
  fun enterPip(ratio: Double) {
    if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.O) return
    activity.runOnUiThread {
      try {
        val p = android.app.PictureInPictureParams.Builder()
        if (ratio.isFinite() && ratio > 0.3 && ratio < 4.0) {
          val h = 1000
          p.setAspectRatio(android.util.Rational((h * ratio).toInt(), h))
        }
        activity.enterPictureInPictureMode(p.build())
      } catch (e: Exception) {
        android.util.Log.w("KellyfinNative", "enterPip failed: $e")
      }
    }
  }

  /** Hides the system bars and turns landscape regardless of auto-rotate; off restores both. */
  @JavascriptInterface
  fun setFullscreen(on: Boolean) {    activity.runOnUiThread {
      val bars = WindowCompat.getInsetsController(activity.window, activity.window.decorView)
      if (on) {
        bars.systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        bars.hide(WindowInsetsCompat.Type.systemBars())
        activity.requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
      } else {
        bars.show(WindowInsetsCompat.Type.systemBars())
        activity.requestedOrientation = ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED
      }
    }
  }
}
