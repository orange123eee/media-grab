# Keep JavaScript and Chaquopy bridge classes/methods intact
-keep class com.mediagrab.app.GallerySaver { *; }
-keepclassmembers class com.mediagrab.app.MainActivity$NativeBridge {
    @android.webkit.JavascriptInterface <methods>;
}
