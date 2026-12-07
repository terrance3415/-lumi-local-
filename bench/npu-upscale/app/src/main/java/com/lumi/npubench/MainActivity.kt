package com.lumi.npubench

import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.WindowManager
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Spinner
import android.widget.TextView
import java.io.File
import java.lang.ref.WeakReference
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

class MainActivity : Activity() {
    private val models = listOf(
        "realesr-general-x4v3-fp16.onnx",
        "realesr-general-x4v3-int8.onnx",
        "quicksrnet-small.onnx",
        "quicksrnet-medium.onnx"
    )
    private val codecs = listOf("video/avc", "video/hevc")
    private val backends = listOf("QNN-HTP", "NNAPI", "GPU", "CPU")
    private val executor = Executors.newSingleThreadExecutor()
    private lateinit var modelSpinner: Spinner
    private lateinit var sourceSpinner: Spinner
    private lateinit var status: TextView
    private lateinit var start: Button
    private var selectedVideo: Uri? = null

    companion object {
        private const val PICK_VIDEO = 1001
        private val running = AtomicBoolean(false)
        private val mainHandler = Handler(Looper.getMainLooper())
        private val history = StringBuilder()
        private var visibleActivity: WeakReference<MainActivity>? = null
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        selectedVideo = savedInstanceState?.getString("video")?.let(Uri::parse)
        val layout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(24, 24, 24, 24)
        }
        val scroll = ScrollView(this)
        setContentView(scroll)
        scroll.addView(layout)
        layout.addView(TextView(this).apply {
            text = "Lumi NPU upscale benchmark"
            textSize = 22f
            gravity = Gravity.CENTER
        })
        layout.addView(TextView(this).apply {
            text = "Place ONNX models in Android/data/$packageName/files/models. Results are saved to Downloads/lumi-npu-bench."
        })
        modelSpinner = Spinner(this)
        modelSpinner.adapter = ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item, listOf("all") + models)
        layout.addView(modelSpinner)
        sourceSpinner = Spinner(this)
        sourceSpinner.adapter = ArrayAdapter(this, android.R.layout.simple_spinner_dropdown_item,
            listOf("Generate 60s and 300s clips", "Selected video"))
        layout.addView(sourceSpinner)
        layout.addView(Button(this).apply {
            text = "Choose video (SAF)"
            setOnClickListener {
                val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE)
                    type = "video/*"
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION)
                }
                try {
                    startActivityForResult(intent, PICK_VIDEO)
                } catch (e: Exception) {
                    log("Cannot open video picker: ${message(e)}")
                }
            }
        })
        start = Button(this).apply { text = "Run benchmark" }
        layout.addView(start)
        status = TextView(this).apply { text = if (history.isEmpty()) "Ready.\n" else history.toString() }
        layout.addView(status)
        visibleActivity = WeakReference(this)
        start.setOnClickListener { startBenchmark() }
        val requestedModel = intent?.getStringExtra("model")
        val index = (listOf("all") + models).indexOf(requestedModel)
        if (index >= 0) modelSpinner.setSelection(index)
        if (savedInstanceState == null && intent?.getBooleanExtra("autoRun", false) == true) {
            startBenchmark()
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        selectedVideo?.let { outState.putString("video", it.toString()) }
        super.onSaveInstanceState(outState)
    }

    @Deprecated("Activity result API is used to avoid an AndroidX dependency")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == PICK_VIDEO && resultCode == RESULT_OK) {
            val uri = data?.data ?: return
            try {
                contentResolver.takePersistableUriPermission(uri, Intent.FLAG_GRANT_READ_URI_PERMISSION)
            } catch (_: SecurityException) {
                // Some document providers only grant a temporary permission.
            }
            selectedVideo = uri
            sourceSpinner.setSelection(1)
            log("Selected video: $uri")
        }
    }

    private fun log(text: String) {
        mainHandler.post {
            history.append(text).append('\n')
            if (history.length > 100_000) history.delete(0, history.length - 100_000)
            visibleActivity?.get()?.status?.text = history.toString()
        }
    }

    private fun message(e: Throwable): String = "${e.javaClass.simpleName}: ${e.message ?: "no details"}"

    private fun startBenchmark() {
        val selected = modelSpinner.selectedItem.toString()
        val chosenModels = if (selected == "all") models else listOf(selected)
        val useSelected = sourceSpinner.selectedItemPosition == 1
        val uri = selectedVideo
        if (useSelected && uri == null) {
            log("Choose a video first.")
            return
        }
        if (!running.compareAndSet(false, true)) {
            log("A benchmark is already running.")
            return
        }
        log("Starting; encoding outputs are temporary and will be deleted.")
        val app = applicationContext
        executor.execute {
            var completed = 0
            var failed = 0
            var unsaved = 0
            val modelDir = app.getExternalFilesDir(null)?.let { File(it, "models") }
            val pipeline = VideoPipeline(app)
            app.cacheDir.listFiles()?.filter {
                (it.name.startsWith("lumi-input-") || it.name.startsWith("lumi-output-")) && it.name.endsWith(".mp4")
            }?.forEach { it.delete() }

            fun executeOne(input: Uri?, inputError: String?, model: String, codec: String, kind: String,
                           minimumMs: Long, backend: String): Boolean {
                val started = Results.timestamp()
                val sampler = TelemetrySampler(app)
                val attempts = mutableListOf<String>()
                val output = File(app.cacheDir, "lumi-output-${UUID.randomUUID()}.mp4")
                var metrics: PipelineMetrics? = null
                var failure: String? = inputError
                log("$kind | $model | $codec | $backend")
                try {
                    sampler.start()
                    val file = modelDir?.let { File(it, model) }
                    if (failure == null && (file == null || !file.isFile || !file.canRead())) {
                        failure = "Missing or unreadable model: ${file?.absolutePath ?: "external files unavailable"}"
                    }
                    if (failure == null && input == null) failure = "No input video"
                    if (failure == null && file != null && input != null) {
                        try {
                            val upscaler = Upscaler(app, file, backend)
                            val measured = try {
                                pipeline.run(input, output, codec, upscaler, minimumMs)
                            } finally {
                                upscaler.close()
                            }
                            check(measured.frames > 0 && measured.elapsedMs > 0 && output.isFile && output.length() > 0) {
                                "Pipeline produced no frames or output"
                            }
                            check(minimumMs == 0L || measured.elapsedMs >= minimumMs) {
                                "Sustained run ended before the requested wall time"
                            }
                            metrics = measured
                            attempts.add("$backend: success")
                        } catch (e: Exception) {
                            failure = message(e)
                            attempts.add("$backend: $failure")
                        } catch (e: LinkageError) {
                            failure = message(e)
                            attempts.add("$backend: $failure")
                        }
                    }
                } catch (e: Exception) {
                    failure = message(e)
                } finally {
                    output.delete()
                }
                val telemetry = sampler.stop()
                val success = metrics != null && failure == null
                val result = RunResult(UUID.randomUUID().toString(), started, Results.timestamp(), model, codec,
                    kind, backend, success, metrics, telemetry, attempts, failure)
                if (success) {
                    completed++
                    val m = metrics
                    log("OK: $backend, ${m.frames} frames, ${"%.2f".format(java.util.Locale.US, m.frames * 1000.0 / m.elapsedMs)} fps; >60s completed=${m.gt60sCompleted}")
                    log("Stage times (ms): decode=${m.decodeMs}, tile=${m.tileMs}, inference=${m.inferMs}, stitch=${m.stitchMs}, encode=${m.encodeMs}; elapsed=${m.elapsedMs}")
                } else {
                    failed++
                    log("FAILED: $failure")
                }
                val drain = if (telemetry.startBatteryPercent != null && telemetry.endBatteryPercent != null &&
                    telemetry.elapsedMs > 0) {
                    (telemetry.startBatteryPercent - telemetry.endBatteryPercent) * 3_600_000.0 / telemetry.elapsedMs
                } else null
                log("Telemetry: battery ${telemetry.startBatteryPercent}% → ${telemetry.endBatteryPercent}% " +
                    "($drain %/hour), charging ${telemetry.chargingAtStart} → ${telemetry.chargingAtEnd}; " +
                    "peak battery ${telemetry.peakBatteryTempC}°C, thermal zone ${telemetry.peakThermalZoneTempC}°C, " +
                    "thermal status ${telemetry.peakThermalStatus}, peak process PSS ${telemetry.peakPssKb} KB")
                try {
                    Results.write(app, result)
                } catch (e: Exception) {
                    unsaved++
                    log("Could not save result: ${message(e)}")
                }
                return success
            }

            fun execute(input: Uri?, inputError: String?, model: String, codec: String, kind: String, minimumMs: Long) {
                for (backend in backends) {
                    val success = executeOne(input, inputError, model, codec, kind, minimumMs, backend)
                    // The sustained run is a single best-available-backend run, not four 10-minute runs.
                    if (minimumMs > 0 && success) break
                }
            }

            try {
                if (useSelected) {
                    for (model in chosenModels) for (codec in codecs) execute(uri, null, model, codec, "selected", 0)
                    val quality = chosenModels.firstOrNull { modelDir?.resolve(it)?.isFile == true } ?: chosenModels.first()
                    execute(uri, null, quality, codecs.first(), "sustained_10min", 600_000)
                } else {
                    for (seconds in listOf(60, 300)) {
                        val clip = File(app.cacheDir, "lumi-input-${UUID.randomUUID()}.mp4")
                        try {
                            log("Generating ${seconds}s clip...")
                            var generationError: String? = null
                            try {
                                pipeline.generateClip(clip, seconds)
                                check(clip.isFile && clip.length() > 0) { "Generated clip is empty" }
                            } catch (e: Exception) {
                                generationError = "Clip generation failed: ${message(e)}"
                                log(generationError)
                            }
                            val input = if (generationError == null) Uri.fromFile(clip) else null
                            for (model in chosenModels) for (codec in codecs) {
                                execute(input, generationError, model, codec, "generated_${seconds}s", 0)
                            }
                            if (seconds == 300) {
                                val quality = chosenModels.firstOrNull { modelDir?.resolve(it)?.isFile == true } ?: chosenModels.first()
                                execute(input, generationError, quality, codecs.first(), "sustained_10min", 600_000)
                            }
                        } finally {
                            clip.delete()
                        }
                    }
                }
            } catch (e: Exception) {
                log("Benchmark stopped: ${message(e)}")
            } finally {
                log("Summary: $completed successful, $failed failed, $unsaved result pairs not saved. Battery drain while charging is not a power measurement.")
                running.set(false)
            }
        }
    }
}
