package com.lumi.npubench

import android.content.Context
import android.graphics.Bitmap
import ai.onnxruntime.OnnxJavaType
import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtProvider
import ai.onnxruntime.OrtSession
import ai.onnxruntime.TensorInfo
import ai.onnxruntime.providers.NNAPIFlags
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.EnumSet
import java.util.UUID
import org.json.JSONArray
import kotlin.math.min
import kotlin.math.roundToInt

data class UpscaleResult(val bitmap: Bitmap, val tileMs: Double, val inferMs: Double, val stitchMs: Double)

/**
 * Runs one NCHW RGB [0,1] -> NCHW RGB [0,1] model. Tiles have a 16-pixel
 * context border, replicated at image edges. Output must have an integer scale.
 *
 * Accelerated sessions reject ORT CPU partitions, and NNAPI disables its CPU
 * device. Profiling verifies that the selected EP executed at least one node.
 * NNAPI does not expose which non-CPU driver actually runs the graph.
 * The ordinary ORT Android AAR need not contain QNN; an appropriate QNN-enabled
 * build and the device's Qualcomm libraries are needed for QNN-HTP.
 */
class Upscaler(context: Context, modelFile: File, private val backend: String) : AutoCloseable {
    private val environment: OrtEnvironment
    private val modelPath = modelFile.absolutePath
    private val nativeLibraryDir = context.applicationInfo.nativeLibraryDir
    private val cacheDir = context.cacheDir
    private var session: OrtSession? = null
    private val inputName: String
    private val inputType: OnnxJavaType
    private val tileHeight: Int
    private val tileWidth: Int
    private var closed = false
    private var verified = false

    init {
        require(modelFile.isFile && modelFile.canRead()) { "Model is missing or unreadable: $modelFile" }
        require(backend in setOf("QNN-HTP", "NNAPI", "GPU", "CPU")) { "Unknown backend: $backend" }
        require(backend != "GPU") {
            "GPU is unsupported: NNAPI does not identify or select a GPU execution device"
        }
        environment = try {
            OrtEnvironment.getEnvironment()
        } catch (e: LinkageError) {
            throw IllegalStateException("Cannot load ONNX Runtime native libraries: ${e.message}", e)
        }
        val provider = when (backend) {
            "QNN-HTP" -> OrtProvider.QNN
            "NNAPI" -> OrtProvider.NNAPI
            else -> OrtProvider.CPU
        }
        val available = try {
            OrtEnvironment.getAvailableProviders()
        } catch (e: LinkageError) {
            throw IllegalStateException("Cannot query ONNX Runtime providers: ${e.message}", e)
        }
        check(available.contains(provider)) {
            "$backend execution provider is not available in this ONNX Runtime build"
        }
        val created = createSession()
        try {
            val inputs = created.inputInfo
            val outputs = created.outputInfo
            require(inputs.size == 1 && outputs.size == 1) { "Model must have exactly one input and one output" }
            val entry = inputs.entries.single()
            val inInfo = entry.value.info as? TensorInfo ?: error("Model input must be a tensor")
            val outInfo = outputs.values.single().info as? TensorInfo ?: error("Model output must be a tensor")
            validateTensor(inInfo, "input")
            validateTensor(outInfo, "output")
            inputName = entry.key
            inputType = inInfo.type
            tileHeight = tileDimension(inInfo.shape[2])
            tileWidth = tileDimension(inInfo.shape[3])
            checkedElements(tileWidth, tileHeight, 3)
            session = created
        } catch (e: Exception) {
            discardProfile(created)
            created.close()
            throw IllegalArgumentException("Unsupported model ${modelFile.name}: ${e.message}", e)
        }
    }

    private fun createSession(): OrtSession {
        val options = try {
            OrtSession.SessionOptions()
        } catch (e: LinkageError) {
            throw IllegalStateException("Cannot load ONNX Runtime session options: ${e.message}", e)
        }
        try {
            if (backend != "CPU") {
                options.addConfigEntry("session.disable_cpu_ep_fallback", "1")
                options.enableProfiling(File(cacheDir, "upscaler-${UUID.randomUUID()}").absolutePath)
            }
            when (backend) {
                "QNN-HTP" -> {
                    val library = File(nativeLibraryDir, "libQnnHtp.so")
                    options.addQnn(mapOf("backend_path" to if (library.isFile) library.absolutePath else "libQnnHtp.so"))
                }
                "NNAPI" -> options.addNnapi(EnumSet.of(NNAPIFlags.CPU_DISABLED))
            }
            return environment.createSession(modelPath, options)
        } catch (e: Exception) {
            throw IllegalStateException("Cannot create $backend session for $modelPath: ${e.message}", e)
        } catch (e: LinkageError) {
            throw IllegalStateException("Cannot load $backend runtime or provider libraries: ${e.message}", e)
        } finally {
            options.close()
        }
    }

    @Synchronized
    fun upscale(input: Bitmap): UpscaleResult {
        check(!closed) { "Upscaler is closed" }
        require(!input.isRecycled && input.width > 0 && input.height > 0) { "Input bitmap is empty or recycled" }
        val haloX = min(16, (tileWidth - 1) / 2)
        val haloY = min(16, (tileHeight - 1) / 2)
        val coreWidth = tileWidth - 2 * haloX
        val coreHeight = tileHeight - 2 * haloY
        var tileNanos = 0L
        var inferNanos = 0L
        var stitchNanos = 0L
        var bitmap: Bitmap? = null
        var scaleX = 0
        var scaleY = 0
        val activeSession = checkNotNull(session) { "Upscaler is closed" }
        try {
            var y = 0
            while (y < input.height) {
                val validHeight = min(coreHeight, input.height - y)
                var x = 0
                while (x < input.width) {
                    val validWidth = min(coreWidth, input.width - x)
                    var start = System.nanoTime()
                    val tensor = makeTile(input, x - haloX, y - haloY)
                    tileNanos += System.nanoTime() - start
                    try {
                        start = System.nanoTime()
                        val result = activeSession.run(mapOf(inputName to tensor))
                        inferNanos += System.nanoTime() - start
                        try {
                            start = System.nanoTime()
                            val output = result[0] as? OnnxTensor ?: error("Model output is not a tensor")
                            val info = output.info
                            validateTensor(info, "output")
                            val shape = info.shape
                            require(shape[0] == 1L && shape[1] == 3L &&
                                shape[2] > 0 && shape[3] > 0 &&
                                shape[2] <= Int.MAX_VALUE && shape[3] <= Int.MAX_VALUE) {
                                "Output must be a concrete [1,3,H,W] tensor"
                            }
                            val outHeight = shape[2].toInt()
                            val outWidth = shape[3].toInt()
                            require(outHeight % tileHeight == 0 && outWidth % tileWidth == 0) {
                                "Output dimensions must be integer multiples of the input tile"
                            }
                            val sx = outWidth / tileWidth
                            val sy = outHeight / tileHeight
                            require(sx > 0 && sy > 0 && sx == sy) { "Model must use the same positive integer scale on both axes" }
                            if (bitmap == null) {
                                scaleX = sx
                                scaleY = sy
                                val width = checkedProduct(input.width, sx)
                                val height = checkedProduct(input.height, sy)
                                checkedProduct(width, height)
                                bitmap = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
                            } else {
                                require(sx == scaleX && sy == scaleY) { "Output scale changed between tiles" }
                            }
                            checkedElements(outWidth, outHeight, 3)
                            val values = output.floatBuffer ?: error("Output must be float or float16")
                            val plane = checkedProduct(outWidth, outHeight)
                            require(values.remaining() == checkedProduct(plane, 3)) { "Unexpected output tensor size" }
                            val copyWidth = checkedProduct(validWidth, sx)
                            val copyHeight = checkedProduct(validHeight, sy)
                            val pixels = IntArray(checkedProduct(copyWidth, copyHeight))
                            for (row in 0 until copyHeight) {
                                val source = (haloY * sy + row) * outWidth + haloX * sx
                                for (col in 0 until copyWidth) {
                                    val i = source + col
                                    val r = channel(values.get(i))
                                    val g = channel(values.get(plane + i))
                                    val b = channel(values.get(2 * plane + i))
                                    pixels[row * copyWidth + col] = (0xff shl 24) or (r shl 16) or (g shl 8) or b
                                }
                            }
                            bitmap!!.setPixels(pixels, 0, copyWidth, x * sx, y * sy, copyWidth, copyHeight)
                            stitchNanos += System.nanoTime() - start
                        } finally {
                            result.close()
                        }
                    } finally {
                        tensor.close()
                    }
                    x += validWidth
                }
                y += validHeight
            }
            if (backend != "CPU" && !verified) {
                verifyProfile(activeSession)
                verified = true
            }
            return UpscaleResult(bitmap!!, tileNanos / 1e6, inferNanos / 1e6, stitchNanos / 1e6)
        } catch (e: Throwable) {
            if (e !is Exception && e !is LinkageError) throw e
            bitmap?.recycle()
            discardProfile(activeSession)
            try {
                activeSession.close()
            } catch (closeError: Exception) {
                e.addSuppressed(closeError)
            }
            session = null
            closed = true
            throw IllegalStateException("$backend upscaling failed: ${e.message}", e)
        }
    }

    private fun verifyProfile(activeSession: OrtSession) {
        val path = activeSession.endProfiling()
        check(path.isNotEmpty()) { "$backend execution could not be verified: profiling unavailable" }
        val file = File(path)
        try {
            val events = JSONArray(file.readText())
            val expected = if (backend == "QNN-HTP") "QNNExecutionProvider" else "NnapiExecutionProvider"
            var found = false
            for (i in 0 until events.length()) {
                val event = events.optJSONObject(i) ?: continue
                val provider = event.optJSONObject("args")?.optString("provider", "") ?: ""
                if (provider == expected) found = true
                check(provider.isEmpty() || provider == expected) {
                    "$backend execution used an unexpected provider: $provider"
                }
            }
            check(found) { "$backend execution could not be verified in the ORT profile" }
        } finally {
            file.delete()
        }
    }

    private fun discardProfile(activeSession: OrtSession) {
        if (backend != "CPU" && !verified) {
            try {
                val path = activeSession.endProfiling()
                if (path.isNotEmpty()) File(path).delete()
            } catch (_: Exception) {
                // Profiling may already have ended.
            }
        }
    }

    private fun makeTile(bitmap: Bitmap, left: Int, top: Int): OnnxTensor {
        val plane = checkedProduct(tileWidth, tileHeight)
        val bytesPerValue = if (inputType == OnnxJavaType.FLOAT) 4 else 2
        val data = ByteBuffer.allocateDirect(checkedProduct(checkedProduct(plane, 3), bytesPerValue))
            .order(ByteOrder.nativeOrder())
        val sourceLeft = left.coerceIn(0, bitmap.width - 1)
        val sourceTop = top.coerceIn(0, bitmap.height - 1)
        val sourceRight = (left.toLong() + tileWidth - 1).coerceIn(0L, (bitmap.width - 1).toLong()).toInt()
        val sourceBottom = (top.toLong() + tileHeight - 1).coerceIn(0L, (bitmap.height - 1).toLong()).toInt()
        val sourceWidth = sourceRight - sourceLeft + 1
        val sourceHeight = sourceBottom - sourceTop + 1
        val pixels = IntArray(checkedProduct(sourceWidth, sourceHeight))
        bitmap.getPixels(pixels, 0, sourceWidth, sourceLeft, sourceTop, sourceWidth, sourceHeight)
        for (c in 0..2) {
            val shift = 16 - c * 8
            for (row in 0 until tileHeight) {
                val sy = (top.toLong() + row).coerceIn(0L, (bitmap.height - 1).toLong()).toInt() - sourceTop
                for (col in 0 until tileWidth) {
                    val sx = (left.toLong() + col).coerceIn(0L, (bitmap.width - 1).toLong()).toInt() - sourceLeft
                    val value = ((pixels[sy * sourceWidth + sx] ushr shift) and 255) / 255.0f
                    if (inputType == OnnxJavaType.FLOAT) data.putFloat(value) else data.putShort(floatToHalf(value))
                }
            }
        }
        data.rewind()
        return OnnxTensor.createTensor(environment, data, longArrayOf(1, 3, tileHeight.toLong(), tileWidth.toLong()), inputType)
    }

    @Synchronized
    override fun close() {
        if (!closed) {
            closed = true
            session?.let {
                discardProfile(it)
                it.close()
            }
            session = null
        }
    }

    private companion object {
        fun validateTensor(info: TensorInfo, name: String) {
            val shape = info.shape
            require(shape.size == 4 && (shape[0] == 1L || shape[0] < 0) &&
                (shape[1] == 3L || shape[1] < 0)) { "$name must be NCHW with batch 1 and 3 channels" }
            require(info.type == OnnxJavaType.FLOAT || info.type == OnnxJavaType.FLOAT16) {
                "$name must be float32 or float16"
            }
        }

        fun tileDimension(value: Long): Int {
            require(value != 0L && value <= Int.MAX_VALUE) { "Invalid input tile dimension: $value" }
            return if (value < 0) 256 else value.toInt()
        }

        fun checkedProduct(a: Int, b: Int): Int {
            val result = a.toLong() * b.toLong()
            require(result in 1..Int.MAX_VALUE.toLong()) { "Image or tensor is too large" }
            return result.toInt()
        }

        fun checkedElements(width: Int, height: Int, channels: Int): Int =
            checkedProduct(checkedProduct(width, height), channels)

        fun channel(value: Float): Int {
            require(!value.isNaN() && !value.isInfinite()) { "Model returned a non-finite pixel" }
            return (value.coerceIn(0f, 1f) * 255f).roundToInt()
        }

        // The input is non-negative and in [0,1], so this covers the required FP16 range.
        fun floatToHalf(value: Float): Short {
            val bits = java.lang.Float.floatToRawIntBits(value)
            val exponent = (bits ushr 23) and 0xff
            val mantissa = bits and 0x7fffff
            if (exponent == 0) return 0
            val halfExponent = exponent - 127 + 15
            if (halfExponent <= 0) {
                if (halfExponent < -10) return 0
                val significand = mantissa or 0x800000
                val shift = 14 - halfExponent
                val rounded = (significand + (1 shl (shift - 1)) - 1 + ((significand ushr shift) and 1)) ushr shift
                return rounded.toShort()
            }
            val rounded = mantissa + 0xfff + ((mantissa ushr 13) and 1)
            return ((halfExponent shl 10) + (rounded ushr 13)).toShort()
        }
    }
}
