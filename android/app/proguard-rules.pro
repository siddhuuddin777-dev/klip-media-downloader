-keep class com.yausername.youtubedl_android.** { *; }
-keep class com.yausername.ffmpeg.** { *; }
-keep class com.fasterxml.jackson.** { *; }
-keepattributes JavascriptInterface
-keepclassmembers class com.klip.downloader.KlipBridge {
    @android.webkit.JavascriptInterface <methods>;
}
