plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.compose)
    alias(libs.plugins.roborazzi)
}

android {
    namespace = "com.samudravani.app"
    compileSdk = 37

    defaultConfig {
        applicationId = "com.samudravani.app"
        minSdk = 26
        targetSdk = 37
        versionCode = 1
        versionName = "0.1.0"
        // Emulator alias for the host machine, where `uvicorn main:app` runs.
        // On a real phone use the computer's LAN IP, e.g. -PapiBaseUrl=http://192.168.1.20:8000
        buildConfigField("String", "API_BASE_URL", "\"${project.findProperty("apiBaseUrl") ?: "http://10.0.2.2:8000"}\"")
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    buildFeatures {
        compose = true
        buildConfig = true
    }
    testOptions {
        unitTests.isIncludeAndroidResources = true
    }
}

dependencies {
    implementation(libs.androidx.core.ktx)
    implementation(libs.androidx.activity.compose)
    implementation(libs.androidx.lifecycle.viewmodel.compose)
    implementation(libs.androidx.lifecycle.runtime.compose)
    implementation(libs.kotlinx.coroutines.android)
    implementation(libs.osmdroid)
    implementation(platform(libs.compose.bom))
    implementation(libs.compose.ui)
    implementation(libs.compose.ui.graphics)
    implementation(libs.compose.ui.tooling.preview)
    implementation(libs.compose.material3)
    debugImplementation(libs.compose.ui.tooling)
    debugImplementation(libs.compose.ui.test.manifest)

    testImplementation(libs.junit)
    testImplementation(libs.robolectric)
    testImplementation(libs.androidx.test.junit)
    testImplementation(platform(libs.compose.bom))
    testImplementation(libs.compose.ui.test.junit4)
    testImplementation(libs.roborazzi)
    testImplementation(libs.roborazzi.compose)
    testImplementation(libs.roborazzi.junit.rule)
}

// Dev convenience: every build (Android Studio's Run included) points each USB-connected phone's
// localhost:8000 at this computer's API (`adb reverse`), so the app reaches `uvicorn main:app`
// without typing adb commands. The link is lost whenever adb restarts; the next Run restores it.
// Never fails the build: no adb, no phone or an unauthorised phone just prints a note.
val adbReverse by tasks.registering {
    val adbFile = androidComponents.sdkComponents.adb
    doLast {
        val adb = adbFile.get().asFile.absolutePath
        fun run(vararg args: String): String = runCatching {
            val p = ProcessBuilder(adb, *args).redirectErrorStream(true).start()
            p.inputStream.bufferedReader().readText().also { p.waitFor() }
        }.getOrDefault("")
        val serials = run("devices").lines().drop(1).map { it.trim().split(Regex("\\s+")) }
            .filter { it.size >= 2 && it[1] == "device" }.map { it[0] }
        if (serials.isEmpty()) println("adbReverse: no connected device")
        serials.forEach { s -> println("adbReverse: $s -> " + run("-s", s, "reverse", "tcp:8000", "tcp:8000").trim().ifEmpty { "ok" }) }
    }
}
tasks.named("preBuild") { dependsOn(adbReverse) }
