package com.lumi.npubench

import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.os.Build
import android.os.Debug
import android.os.Environment
import android.os.PowerManager
import android.os.SystemClock
import android.provider.MediaStore
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.atomic.AtomicBoolean

internal data class Telemetry(
    val elapsedMs: Long,
    val startBatteryPercent: Double?,
    val endBatteryPercent: Double?,
    val startChargeMicroAh: Int?,
    val endChargeMicroAh: Int?,
    val chargingAtStart: Boolean?,
    val chargingAtEnd: Boolean?,
    val batteryTempStartC: Double?,
    val batteryTempEndC: Double?,
    val peakBatteryTempC: Double?,
    val peakThermalZoneTempC: Double?,
    val thermalStatusStart: Int?,
    val thermalStatusEnd: Int?,
    val peakThermalStatus: Int?,
    val peakPssKb: Int
)

/** Best-effort measurements; inaccessible sensors and unsupported battery properties remain null. */
internal class TelemetrySampler(private val context: Context) {
    private data class Sample(
        val percent: Double?, val charge: Int?, val charging: Boolean?, val batteryTemp: Double?,
        val zoneTemp: Double?, val thermal: Int?, val pss: Int
    )

    private val active = AtomicBoolean(false)
    private val samples = ArrayList<Sample>()
    private var thread: Thread? = null
    private var startedMs = 0L

    private fun sample(): Sample {
        val battery = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = battery?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = battery?.getIntExtra(BatteryManager.EXTRA_SCALE, -1) ?: -1
        val status = battery?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
        val rawTemp = battery?.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, Int.MIN_VALUE) ?: Int.MIN_VALUE
        val manager = context.getSystemService(Context.BATTERY_SERVICE) as? BatteryManager
        val charge = manager?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CHARGE_COUNTER)
            ?.takeIf { it != Int.MIN_VALUE && it >= 0 }
        val power = context.getSystemService(Context.POWER_SERVICE) as? PowerManager
        val thermal = if (Build.VERSION.SDK_INT >= 29) power?.currentThermalStatus else null
        val zone = runCatching {
            File("/sys/class/thermal").listFiles()?.filter { it.name.matches(Regex("thermal_zone\\d+")) }
                ?.mapNotNull { dir ->
                    val raw = runCatching { File(dir, "temp").readText().trim().toDouble() }.getOrNull()
                    val c = raw?.let { if (it > 1000) it / 1000.0 else it }
                    c?.takeIf { it in -20.0..150.0 }
                }?.maxOrNull()
        }.getOrNull()
        val memory = Debug.MemoryInfo()
        Debug.getMemoryInfo(memory)
        return Sample(
            if (level >= 0 && scale > 0) level * 100.0 / scale else null, charge,
            when (status) {
                BatteryManager.BATTERY_STATUS_CHARGING, BatteryManager.BATTERY_STATUS_FULL -> true
                BatteryManager.BATTERY_STATUS_DISCHARGING, BatteryManager.BATTERY_STATUS_NOT_CHARGING -> false
                else -> null
            },
            if (rawTemp != Int.MIN_VALUE) rawTemp / 10.0 else null, zone, thermal, memory.totalPss
        )
    }

    fun start() {
        startedMs = SystemClock.elapsedRealtime()
        samples.add(sample())
        active.set(true)
        thread = Thread {
            while (active.get()) {
                try {
                    Thread.sleep(1000)
                } catch (_: InterruptedException) {
                    break
                }
                if (active.get()) synchronized(samples) { samples.add(sample()) }
            }
        }.also { it.name = "benchmark-telemetry"; it.start() }
    }

    fun stop(): Telemetry {
        active.set(false)
        thread?.interrupt()
        thread?.join()
        samples.add(sample())
        val elapsedMs = (SystemClock.elapsedRealtime() - startedMs).coerceAtLeast(0)
        val first = samples.first()
        val last = samples.last()
        return Telemetry(elapsedMs, first.percent, last.percent, first.charge, last.charge, first.charging, last.charging,
            first.batteryTemp, last.batteryTemp, samples.mapNotNull { it.batteryTemp }.maxOrNull(),
            samples.mapNotNull { it.zoneTemp }.maxOrNull(), first.thermal, last.thermal,
            samples.mapNotNull { it.thermal }.maxOrNull(), samples.maxOf { it.pss })
    }
}

internal data class RunResult(
    val id: String,
    val startedAt: String,
    val endedAt: String,
    val model: String,
    val codec: String,
    val kind: String,
    val backend: String?,
    val success: Boolean,
    val metrics: PipelineMetrics?,
    val telemetry: Telemetry,
    val attempts: List<String>,
    val error: String?
)

internal object Results {
    fun timestamp(): String = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US).apply {
        timeZone = TimeZone.getTimeZone("UTC")
    }.format(Date())

    private fun value(value: Any?): Any = value ?: JSONObject.NULL

    fun json(result: RunResult): JSONObject {
        val m = result.metrics
        val t = result.telemetry
        val fps = if (m != null && m.elapsedMs > 0) m.frames * 1000.0 / m.elapsedMs else null
        return JSONObject().apply {
            put("schema_version", 1)
            put("id", result.id)
            put("started_at_utc", result.startedAt)
            put("ended_at_utc", result.endedAt)
            put("model", result.model)
            put("codec", result.codec)
            put("kind", result.kind)
            put("backend", value(result.backend))
            put("success", result.success)
            put("error", value(result.error))
            put("attempts", JSONArray(result.attempts))
            put("device", JSONObject().apply {
                put("manufacturer", Build.MANUFACTURER)
                put("model", Build.MODEL)
                put("device", Build.DEVICE)
                put("hardware", Build.HARDWARE)
                put("board", Build.BOARD)
                put("soc_manufacturer", if (Build.VERSION.SDK_INT >= 31) Build.SOC_MANUFACTURER else JSONObject.NULL)
                put("soc_model", if (Build.VERSION.SDK_INT >= 31) Build.SOC_MODEL else JSONObject.NULL)
                put("android_sdk", Build.VERSION.SDK_INT)
            })
            put("metrics", if (m == null) JSONObject.NULL else JSONObject().apply {
                put("frames", m.frames)
                put("source_duration_ms", m.sourceDurationMs)
                put("elapsed_ms", m.elapsedMs)
                put("fps", value(fps))
                put("decode_ms", m.decodeMs)
                put("tile_ms", m.tileMs)
                put("infer_ms", m.inferMs)
                put("stitch_ms", m.stitchMs)
                put("encode_ms", m.encodeMs)
                put("gt60s_completed", m.gt60sCompleted)
            })
            put("telemetry", JSONObject().apply {
                put("sample_elapsed_ms", t.elapsedMs)
                put("start_battery_percent", value(t.startBatteryPercent))
                put("end_battery_percent", value(t.endBatteryPercent))
                put("battery_drain_percent", value(if (t.startBatteryPercent != null && t.endBatteryPercent != null) t.startBatteryPercent - t.endBatteryPercent else null))
                put("battery_drain_percent_per_hour", value(if (t.startBatteryPercent != null && t.endBatteryPercent != null && t.elapsedMs > 0) (t.startBatteryPercent - t.endBatteryPercent) * 3_600_000.0 / t.elapsedMs else null))
                put("start_charge_uah", value(t.startChargeMicroAh))
                put("end_charge_uah", value(t.endChargeMicroAh))
                put("charge_drain_uah", value(if (t.startChargeMicroAh != null && t.endChargeMicroAh != null) t.startChargeMicroAh - t.endChargeMicroAh else null))
                put("charging_at_start", value(t.chargingAtStart))
                put("charging_at_end", value(t.chargingAtEnd))
                put("battery_temp_start_c", value(t.batteryTempStartC))
                put("battery_temp_end_c", value(t.batteryTempEndC))
                put("peak_battery_temp_c", value(t.peakBatteryTempC))
                put("peak_thermal_zone_temp_c", value(t.peakThermalZoneTempC))
                put("thermal_status_start", value(t.thermalStatusStart))
                put("thermal_status_end", value(t.thermalStatusEnd))
                put("peak_thermal_status", value(t.peakThermalStatus))
                put("peak_process_pss_kb", t.peakPssKb)
            })
        }
    }

    private fun flatten(prefix: String, obj: JSONObject, result: MutableMap<String, String>) {
        val keys = obj.keys()
        while (keys.hasNext()) {
            val key = keys.next()
            val name = if (prefix.isEmpty()) key else "${prefix}_$key"
            val v = obj.get(key)
            if (v is JSONObject) flatten(name, v, result)
            else result[name] = if (v == JSONObject.NULL) "" else v.toString()
        }
    }

    private fun csv(json: JSONObject): String {
        val fields = linkedMapOf<String, String>()
        flatten("", json, fields)
        fun quote(s: String) = "\"" + s.replace("\"", "\"\"") + "\""
        return fields.keys.joinToString(",", transform = ::quote) + "\r\n" +
            fields.values.joinToString(",", transform = ::quote) + "\r\n"
    }

    fun write(context: Context, result: RunResult) {
        check(Build.VERSION.SDK_INT >= 29) { "Saving to Downloads without storage permission requires Android 10 or later" }
        val json = json(result)
        val written = ArrayList<android.net.Uri>()
        try {
            for ((extension, mime, body) in listOf(
                Triple("json", "application/json", json.toString(2)),
                Triple("csv", "text/csv", csv(json))
            )) {
                val values = ContentValues().apply {
                    put(MediaStore.MediaColumns.DISPLAY_NAME, "lumi-${result.id}.$extension")
                    put(MediaStore.MediaColumns.MIME_TYPE, mime)
                    put(MediaStore.MediaColumns.RELATIVE_PATH, "${Environment.DIRECTORY_DOWNLOADS}/lumi-npu-bench")
                    put(MediaStore.MediaColumns.IS_PENDING, 1)
                }
                val resolver = context.contentResolver
                val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                    ?: error("Could not create $extension result in Downloads")
                written.add(uri)
                val stream = resolver.openOutputStream(uri) ?: error("Could not open $extension result")
                stream.bufferedWriter(Charsets.UTF_8).use { it.write(body) }
            }
            for (uri in written) {
                val values = ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }
                check(context.contentResolver.update(uri, values, null, null) == 1) { "Could not publish result" }
            }
        } catch (e: Exception) {
            written.forEach { runCatching { context.contentResolver.delete(it, null, null) } }
            throw e
        }
    }
}
