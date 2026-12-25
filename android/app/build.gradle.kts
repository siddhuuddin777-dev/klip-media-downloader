plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.klip.downloader"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.klip.downloader"
        minSdk = 24
        targetSdk = 35
        versionCode = 6
        versionName = "1.2.3"

        ndk {
            // Focus on arm64-v8a to keep the standalone APK compact for modern Android phones.
            // Pass -PuniversalApk=true to bundle armeabi-v7a as well.
            if (project.findProperty("universalApk") == "true") {
                abiFilters += listOf("arm64-v8a", "armeabi-v7a")
            } else {
                abiFilters += listOf("arm64-v8a")
            }
        }
    }

    val keystorePath = System.getenv("KLIP_KEYSTORE_PATH")
    if (!keystorePath.isNullOrBlank()) {
        signingConfigs {
            create("release") {
                storeFile = file(keystorePath)
                storePassword = System.getenv("KLIP_KEYSTORE_PASSWORD")
                keyAlias = System.getenv("KLIP_KEY_ALIAS")
                keyPassword = System.getenv("KLIP_KEY_PASSWORD")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            isShrinkResources = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
            signingConfig = if (!keystorePath.isNullOrBlank()) {
                signingConfigs.getByName("release")
            } else {
                signingConfigs.getByName("debug")
            }
        }
        debug {
            applicationIdSuffix = ""
        }
    }

    packaging {
        jniLibs {
            // Required by youtubedl-android so embedded Python & FFmpeg payloads extract cleanly.
            useLegacyPackaging = true
        }
        resources {
            excludes += setOf(
                "META-INF/LICENSE*",
                "META-INF/NOTICE*",
                "META-INF/DEPENDENCIES"
            )
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    val youtubedlVersion = "0.18.1"
    implementation("io.github.junkfood02.youtubedl-android:library:$youtubedlVersion")
    implementation("io.github.junkfood02.youtubedl-android:ffmpeg:$youtubedlVersion")

    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.activity:activity-ktx:1.9.3")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.8.1")
}
