import java.io.File

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val appVersionName = "1.9.28"
val appVersionCode = 10928

android {
    namespace = "com.xmum.attendance"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.xmum.attendance"
        minSdk = 26
        targetSdk = 35
        versionCode = appVersionCode
        versionName = appVersionName
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }

    val ksPath = System.getenv("XMUM_ANDROID_KEYSTORE_PATH")?.trim().orEmpty()
    val ksPass = System.getenv("XMUM_ANDROID_KEYSTORE_PASS").orEmpty()
    val keyAliasVal = System.getenv("XMUM_ANDROID_KEY_ALIAS").orEmpty()
    val keyPassVal = System.getenv("XMUM_ANDROID_KEY_PASS").orEmpty()
    val hasReleaseKeystore = ksPath.isNotEmpty() && File(ksPath).isFile && ksPass.isNotEmpty() && keyAliasVal.isNotEmpty()

    signingConfigs {
        if (hasReleaseKeystore) {
            create("release") {
                storeFile = File(ksPath)
                storePassword = ksPass
                keyAlias = keyAliasVal
                keyPassword = keyPassVal.ifEmpty { ksPass }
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
            signingConfig = if (hasReleaseKeystore) {
                signingConfigs.getByName("release")
            } else {
                signingConfigs.getByName("debug")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    buildFeatures {
        buildConfig = true
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    testOptions {
        unitTests.isReturnDefaultValues = true
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.google.android.material:material:1.12.0")

    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
