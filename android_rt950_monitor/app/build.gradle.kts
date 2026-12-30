plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.uv5rstudio.rt950monitor"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.uv5rstudio.rt950monitor"
        minSdk = 26
        targetSdk = 34
        versionCode = 2
        versionName = "1.0.2"
    }

    signingConfigs {
        create("permanent") {
            storeFile = file("../release-key.jks")
            storePassword = "rt950pass"
            keyAlias = "rt950key"
            keyPassword = "rt950pass"
        }
    }

    buildTypes {
        debug {
            signingConfig = signingConfigs.getByName("permanent")
        }
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("permanent")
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
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.google.android.material:material:1.12.0")
}
