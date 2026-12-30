plugins {
    id("com.android.application")
}

android {
    namespace = "com.pjunod.effort"
    compileSdk = 37

    defaultConfig {
        applicationId = "com.pjunod.effort"
        minSdk = 29
        targetSdk = 37
        // Store uploads pass a unique, increasing build number: -PeffortVersionCode=N
        versionCode = (findProperty("effortVersionCode") as String?)?.toInt() ?: 1
        versionName = (findProperty("effortVersionName") as String?) ?: "1.0"
    }

    // Release (Play upload) signing comes from the signing env file on the
    // publishing Mac; without it a release build is left unsigned.
    val uploadKeystore = System.getenv("EFFORT_ANDROID_KEYSTORE")
    signingConfigs {
        if (uploadKeystore != null) {
            create("upload") {
                storeFile = file(uploadKeystore)
                storePassword = System.getenv("EFFORT_ANDROID_STORE_PASSWORD")
                keyAlias = System.getenv("EFFORT_ANDROID_KEY_ALIAS")
                keyPassword = System.getenv("EFFORT_ANDROID_KEY_PASSWORD")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            if (uploadKeystore != null) signingConfig = signingConfigs.getByName("upload")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

dependencies {
    implementation("com.google.android.material:material:1.14.0")
}

// A release bundle without the upload key is unsigned and Play rejects it;
// fail at build time instead of discovering that at upload.
tasks.matching { it.name == "bundleRelease" || it.name == "assembleRelease" }.configureEach {
    doFirst {
        if (System.getenv("EFFORT_ANDROID_KEYSTORE") == null) {
            throw GradleException("EFFORT_ANDROID_KEYSTORE is not set: source the Effort signing env before a release build")
        }
    }
}
