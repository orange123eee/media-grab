import java.io.File

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

val syncMediaGrabPython by tasks.registering(Sync::class) {
    from(rootProject.file("../media_grab")) {
        exclude("**/__pycache__/**", "**/*.pyc", "**/*.pyo")
    }
    into(file("src/main/python/media_grab"))
}

tasks.named("preBuild") {
    dependsOn(syncMediaGrabPython)
}

android {
    namespace = "com.mediagrab.app"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.mediagrab.app"
        minSdk = 24
        targetSdk = 34
        versionCode = (project.findProperty("versionCode") as String?)?.toIntOrNull() ?: 1
        versionName = (project.findProperty("versionName") as String?) ?: "1.0.0"

        ndk {
            abiFilters += listOf("arm64-v8a")
        }
    }

    signingConfigs {
        create("release") {
            val envKs = System.getenv("ANDROID_KEYSTORE_FILE")
            val defaultKs = file("mediagrab-signing.keystore")
            val ksFile = if (!envKs.isNullOrBlank()) File(envKs) else defaultKs
            if (ksFile.exists()) {
                storeFile = ksFile
                storePassword = System.getenv("ANDROID_KEYSTORE_PASSWORD") ?: "mediagrab"
                keyAlias = System.getenv("ANDROID_KEY_ALIAS") ?: "mediagrab"
                keyPassword = System.getenv("ANDROID_KEY_PASSWORD") ?: "mediagrab"
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro"
            )
            val relSign = signingConfigs.getByName("release")
            if (relSign.storeFile != null) {
                signingConfig = relSign
            }
        }
    }

    buildFeatures {
        buildConfig = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

chaquopy {
    defaultConfig {
        version = "3.11"
        val bp = (project.findProperty("buildPython") as String?)?.trim()
        if (!bp.isNullOrEmpty()) {
            buildPython(bp)
        }
        pip {
            install("certifi")
        }
        extractPackages("media_grab")
    }
    sourceSets {
        getByName("main") {
            srcDir("src/main/python")
        }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.activity:activity-ktx:1.9.2")
}
