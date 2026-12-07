package com.lumi.npubench

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaCodecList
import android.media.MediaExtractor
import android.media.MediaFormat
import android.media.MediaMuxer
import android.media.Image
import android.net.Uri
import android.opengl.EGL14
import android.opengl.EGLExt
import android.opengl.GLES20
import android.opengl.GLUtils
import android.os.Build
import android.os.SystemClock
import android.view.Surface
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.max
import kotlin.math.min

data class PipelineMetrics(
    val frames: Long,
    val sourceDurationMs: Long,
    val elapsedMs: Long,
    val decodeMs: Double,
    val tileMs: Double,
    val inferMs: Double,
    val stitchMs: Double,
    val encodeMs: Double,
    val gt60sCompleted: Boolean
)

class VideoPipeline(private val context: Context) {
    fun generateClip(output: File, durationSeconds: Int) {
        require(durationSeconds > 0) { "durationSeconds must be positive" }
        val totalFrames = durationSeconds.toLong() * 24L
        var writer: VideoWriter? = null
        var bitmap: Bitmap? = null
        var outputTouched = false
        try {
            outputTouched = true
            writer = VideoWriter(output, "video/avc", 640, 480)
            bitmap = Bitmap.createBitmap(640, 480, Bitmap.Config.ARGB_8888)
            val canvas = Canvas(bitmap)
            val paint = Paint(Paint.ANTI_ALIAS_FLAG)
            for (frame in 0 until totalFrames) {
                canvas.drawColor(Color.rgb(20, 35, 55))
                paint.color = Color.rgb(80, 175, 220)
                canvas.drawCircle((frame % 560).toFloat() + 40f, 240f, 35f, paint)
                paint.color = Color.WHITE
                paint.textSize = 32f
                canvas.drawText("Frame $frame", 24f, 55f, paint)
                writer.write(bitmap, frame * 1_000_000L / 24L)
            }
            writer.finish()
        } catch (t: Throwable) {
            writer?.close()
            writer = null
            if (outputTouched) output.delete()
            throw t
        } finally {
            bitmap?.recycle()
            writer?.close()
        }
    }

    fun run(
        input: Uri,
        output: File,
        codec: String,
        upscaler: Upscaler,
        minDurationMs: Long = 0
    ): PipelineMetrics {
        require(codec == "video/avc" || codec == "video/hevc") { "Unsupported codec: $codec" }
        require(minDurationMs >= 0) { "minDurationMs must not be negative" }
        if (input.scheme == "file") {
            require(File(requireNotNull(input.path)).canonicalFile != output.canonicalFile) {
                "Input and output must be different files"
            }
        }
        val started = SystemClock.elapsedRealtime()
        var writer: VideoWriter? = null
        var frames = 0L
        var sourceDurationUs = 0L
        var completedLongPass = false
        var nextPtsUs = 0L
        var decodeNs = 0L
        var encodeNs = 0L
        var tileMs = 0.0
        var inferMs = 0.0
        var stitchMs = 0.0
        var outputTouched = false
        try {
            do {
                val extractor = MediaExtractor()
                var decoder: MediaCodec? = null
                try {
                    if (input.scheme == "file") {
                        extractor.setDataSource(requireNotNull(input.path))
                    } else {
                        extractor.setDataSource(context, input, null)
                    }
                    val track = (0 until extractor.trackCount).firstOrNull {
                        extractor.getTrackFormat(it).getString(MediaFormat.KEY_MIME)?.startsWith("video/") == true
                    } ?: throw IllegalArgumentException("Input contains no video track")
                    extractor.selectTrack(track)
                    val format = extractor.getTrackFormat(track)
                    val mime = requireNotNull(format.getString(MediaFormat.KEY_MIME))
                    val rotation = if (format.containsKey(MediaFormat.KEY_ROTATION)) {
                        format.getInteger(MediaFormat.KEY_ROTATION)
                    } else 0
                    require(rotation in listOf(0, 90, 180, 270)) { "Invalid video rotation: $rotation" }
                    format.setInteger(
                        MediaFormat.KEY_COLOR_FORMAT,
                        MediaCodecInfo.CodecCapabilities.COLOR_FormatYUV420Flexible
                    )
                    decoder = createCodec(mime, false, format)
                    decoder.start()
                    val info = MediaCodec.BufferInfo()
                    var inputEnded = false
                    var outputEnded = false
                    var passFrames = 0L
                    var firstSourcePts = Long.MAX_VALUE
                    var lastSourcePts = Long.MIN_VALUE
                    var previousSourcePts = Long.MIN_VALUE
                    var frameStepUs = 1_000_000L / 24L
                    var lastWrittenPts = nextPtsUs - 1
                    var lastProgress = SystemClock.elapsedRealtime()
                    while (!outputEnded) {
                        val decodeStart = System.nanoTime()
                        var progressed = false
                        if (!inputEnded) {
                            val index = decoder.dequeueInputBuffer(10_000)
                            if (index >= 0) {
                                val buffer = requireNotNull(decoder.getInputBuffer(index))
                                buffer.clear()
                                val size = extractor.readSampleData(buffer, 0)
                                if (size < 0) {
                                    decoder.queueInputBuffer(index, 0, 0, 0, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
                                    inputEnded = true
                                } else {
                                    decoder.queueInputBuffer(index, 0, size, extractor.sampleTime, 0)
                                    extractor.advance()
                                }
                                progressed = true
                            }
                        }
                        val index = decoder.dequeueOutputBuffer(info, 10_000)
                        decodeNs += System.nanoTime() - decodeStart
                        if (index >= 0) {
                            progressed = true
                            try {
                                if (info.size > 0) {
                                    val conversionStart = System.nanoTime()
                                    val image = decoder.getOutputImage(index)
                                        ?: throw IllegalStateException("Decoder does not expose YUV output images")
                                    val source = try { imageToBitmap(image) } finally { image.close() }
                                    decodeNs += System.nanoTime() - conversionStart
                                    var resultBitmap: Bitmap? = null
                                    try {
                                        val result = upscaler.upscale(source)
                                        resultBitmap = result.bitmap
                                        tileMs += result.tileMs
                                        inferMs += result.inferMs
                                        stitchMs += result.stitchMs
                                        if (writer == null) {
                                            outputTouched = true
                                            writer = VideoWriter(output, codec, resultBitmap.width, resultBitmap.height, rotation)
                                        }
                                        val pts = info.presentationTimeUs
                                        if (firstSourcePts == Long.MAX_VALUE) firstSourcePts = pts
                                        firstSourcePts = min(firstSourcePts, pts)
                                        lastSourcePts = max(lastSourcePts, pts)
                                        if (previousSourcePts != Long.MIN_VALUE && pts > previousSourcePts) {
                                            frameStepUs = pts - previousSourcePts
                                        }
                                        previousSourcePts = pts
                                        val outputPts = max(lastWrittenPts + 1, nextPtsUs + max(0L, pts - firstSourcePts))
                                        val encodeStart = System.nanoTime()
                                        writer.write(resultBitmap, outputPts)
                                        encodeNs += System.nanoTime() - encodeStart
                                        lastWrittenPts = outputPts
                                        passFrames++
                                        frames++
                                    } finally {
                                        if (resultBitmap !== source) resultBitmap?.recycle()
                                        source.recycle()
                                    }
                                }
                                outputEnded = info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0
                            } finally {
                                decoder.releaseOutputBuffer(index, false)
                            }
                        } else if (index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                            progressed = true
                        }
                        if (progressed) lastProgress = SystemClock.elapsedRealtime()
                        check(SystemClock.elapsedRealtime() - lastProgress < 30_000) { "Decoder stalled" }
                    }
                    check(passFrames > 0) { "Input video has no decodable frames" }
                    val passDurationUs = max(0L, lastSourcePts - firstSourcePts)
                    sourceDurationUs = max(sourceDurationUs, passDurationUs)
                    if (passDurationUs > 60_000_000L) completedLongPass = true
                    nextPtsUs = lastWrittenPts + max(1L, frameStepUs)
                } finally {
                    decoder?.let { runCatching { it.stop() }; runCatching { it.release() } }
                    runCatching { extractor.release() }
                }
            } while (SystemClock.elapsedRealtime() - started < minDurationMs)
            val encodeStart = System.nanoTime()
            val encodedFrames = requireNotNull(writer).finish()
            encodeNs += System.nanoTime() - encodeStart
            check(encodedFrames == frames) { "Encoder produced $encodedFrames frames for $frames inputs" }
            return PipelineMetrics(
                frames, sourceDurationUs / 1000, SystemClock.elapsedRealtime() - started,
                decodeNs / 1_000_000.0, tileMs, inferMs, stitchMs,
                encodeNs / 1_000_000.0, completedLongPass
            )
        } catch (t: Throwable) {
            writer?.close()
            writer = null
            if (outputTouched) output.delete()
            throw t
        } finally {
            writer?.close()
        }
    }
}

private fun codecCandidates(mime: String, encoder: Boolean): List<MediaCodecInfo> {
    check(Build.VERSION.SDK_INT >= 29) { "Hardware codec identification requires Android 10 or later" }
    return MediaCodecList(MediaCodecList.ALL_CODECS).codecInfos.filter { info ->
        info.isHardwareAccelerated &&
        info.isEncoder == encoder && info.supportedTypes.any { it.equals(mime, ignoreCase = true) } &&
            runCatching {
                val color = if (encoder) MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface
                else MediaCodecInfo.CodecCapabilities.COLOR_FormatYUV420Flexible
                info.getCapabilitiesForType(mime).colorFormats.contains(color)
            }.getOrDefault(false)
    }
}

private fun createCodec(mime: String, encoder: Boolean, format: MediaFormat): MediaCodec {
    var failure: Throwable? = null
    for (candidate in codecCandidates(mime, encoder)) {
        var codec: MediaCodec? = null
        try {
            codec = MediaCodec.createByCodecName(candidate.name)
            codec.configure(format, null, null, if (encoder) MediaCodec.CONFIGURE_FLAG_ENCODE else 0)
            return codec
        } catch (e: Exception) {
            failure = e
            codec?.let { runCatching { it.release() } }
        }
    }
    throw IllegalStateException("No usable hardware ${if (encoder) "encoder" else "image decoder"} for $mime", failure)
}

private fun imageToBitmap(image: Image): Bitmap {
    require(image.format == android.graphics.ImageFormat.YUV_420_888) { "Expected YUV_420_888 decoder output" }
    val crop = image.cropRect
    val width = crop.width()
    val height = crop.height()
    val planes = image.planes
    require(planes.size == 3)
    val y = planes[0].buffer.duplicate()
    val u = planes[1].buffer.duplicate()
    val v = planes[2].buffer.duplicate()
    val yBase = y.position()
    val uBase = u.position()
    val vBase = v.position()
    val pixels = IntArray(width * height)
    for (row in 0 until height) {
        for (col in 0 until width) {
            val x = crop.left + col
            val yy = crop.top + row
            val luma = (y.get(yBase + yy * planes[0].rowStride + x * planes[0].pixelStride).toInt() and 255) - 16
            val cb = (u.get(uBase + (yy / 2) * planes[1].rowStride + (x / 2) * planes[1].pixelStride).toInt() and 255) - 128
            val cr = (v.get(vBase + (yy / 2) * planes[2].rowStride + (x / 2) * planes[2].pixelStride).toInt() and 255) - 128
            val c = max(0, luma) * 298
            val r = ((c + 409 * cr + 128) shr 8).coerceIn(0, 255)
            val g = ((c - 100 * cb - 208 * cr + 128) shr 8).coerceIn(0, 255)
            val b = ((c + 516 * cb + 128) shr 8).coerceIn(0, 255)
            pixels[row * width + col] = Color.rgb(r, g, b)
        }
    }
    return Bitmap.createBitmap(pixels, width, height, Bitmap.Config.ARGB_8888)
}

private class VideoWriter(output: File, mime: String, private val width: Int, private val height: Int, rotation: Int = 0) {
    private var codec: MediaCodec? = null
    private var surface: Surface? = null
    private var renderer: BitmapRenderer? = null
    private var muxer: MediaMuxer? = null
    private var muxerStarted = false
    private var track = -1
    private var finished = false
    private var encodedFrames = 0L
    private var lastOutputPts = -1L
    private val info = MediaCodec.BufferInfo()

    init {
        require(width > 0 && height > 0 && width % 2 == 0 && height % 2 == 0) {
            "Encoder dimensions must be positive and even"
        }
        try {
            val format = MediaFormat.createVideoFormat(mime, width, height)
            format.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
            format.setInteger(MediaFormat.KEY_BIT_RATE, (width.toLong() * height * 24 * 2 / 10).coerceIn(1_000_000, Int.MAX_VALUE.toLong()).toInt())
            format.setInteger(MediaFormat.KEY_FRAME_RATE, 24)
            format.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1)
            if (Build.VERSION.SDK_INT >= 29) format.setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0)
            codec = createCodec(mime, true, format)
            surface = requireNotNull(codec).createInputSurface()
            requireNotNull(codec).start()
            renderer = BitmapRenderer(requireNotNull(surface))
            muxer = MediaMuxer(output.absolutePath, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)
            requireNotNull(muxer).setOrientationHint(rotation)
        } catch (t: Throwable) {
            close()
            throw t
        }
    }

    fun write(bitmap: Bitmap, ptsUs: Long) {
        check(!finished)
        require(bitmap.width == width && bitmap.height == height) { "Upscaler changed output dimensions" }
        drain(false)
        requireNotNull(renderer).draw(bitmap, ptsUs)
        drain(false)
    }

    fun finish(): Long {
        check(!finished)
        finished = true
        requireNotNull(codec).signalEndOfInputStream()
        drain(true)
        check(muxerStarted && encodedFrames > 0) { "Encoder produced no video" }
        requireNotNull(muxer).stop()
        muxerStarted = false
        return encodedFrames
    }

    private fun drain(waitForEos: Boolean) {
        val codec = requireNotNull(codec)
        var lastProgress = SystemClock.elapsedRealtime()
        while (true) {
            val index = codec.dequeueOutputBuffer(info, if (waitForEos) 10_000 else 0)
            when {
                index == MediaCodec.INFO_TRY_AGAIN_LATER -> {
                    if (!waitForEos) return
                    check(SystemClock.elapsedRealtime() - lastProgress < 30_000) { "Encoder stalled" }
                }
                index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> {
                    check(!muxerStarted) { "Encoder format changed twice" }
                    track = requireNotNull(muxer).addTrack(codec.outputFormat)
                    requireNotNull(muxer).start()
                    muxerStarted = true
                    lastProgress = SystemClock.elapsedRealtime()
                }
                index >= 0 -> {
                    try {
                        if (info.size > 0 && info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG == 0) {
                            check(muxerStarted) { "Encoded data before output format" }
                            check(info.presentationTimeUs > lastOutputPts) { "Non-monotonic encoded timestamps" }
                            val data = requireNotNull(codec.getOutputBuffer(index))
                            data.position(info.offset)
                            data.limit(info.offset + info.size)
                            requireNotNull(muxer).writeSampleData(track, data, info)
                            lastOutputPts = info.presentationTimeUs
                            encodedFrames++
                        }
                        if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) return
                    } finally {
                        codec.releaseOutputBuffer(index, false)
                    }
                    lastProgress = SystemClock.elapsedRealtime()
                }
            }
        }
    }

    fun close() {
        renderer?.let { runCatching { it.close() } }
        surface?.let { runCatching { it.release() } }
        codec?.let { runCatching { it.stop() }; runCatching { it.release() } }
        muxer?.let {
            if (muxerStarted) runCatching { it.stop() }
            runCatching { it.release() }
        }
    }
}

private class BitmapRenderer(surface: Surface) {
    private val display = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
    private var eglContext = EGL14.EGL_NO_CONTEXT
    private var eglSurface = EGL14.EGL_NO_SURFACE
    private var program = 0
    private var texture = 0
    private val vertices = ByteBuffer.allocateDirect(16 * 4).order(ByteOrder.nativeOrder()).asFloatBuffer().apply {
        put(floatArrayOf(-1f, -1f, 0f, 1f, 1f, -1f, 1f, 1f, -1f, 1f, 0f, 0f, 1f, 1f, 1f, 0f))
        position(0)
    }

    init {
        try {
            check(display != EGL14.EGL_NO_DISPLAY && EGL14.eglInitialize(display, IntArray(2), 0, IntArray(2), 0)) { "EGL initialization failed" }
            val configs = arrayOfNulls<android.opengl.EGLConfig>(1)
            val count = IntArray(1)
            val attrs = intArrayOf(EGL14.EGL_RED_SIZE, 8, EGL14.EGL_GREEN_SIZE, 8, EGL14.EGL_BLUE_SIZE, 8,
                EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT, 0x3142, 1, EGL14.EGL_NONE)
            check(EGL14.eglChooseConfig(display, attrs, 0, configs, 0, 1, count, 0) && count[0] > 0) { "No recordable EGL configuration" }
            val config = requireNotNull(configs[0])
            eglContext = EGL14.eglCreateContext(display, config, EGL14.EGL_NO_CONTEXT, intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE), 0)
            check(eglContext != EGL14.EGL_NO_CONTEXT) { "EGL context creation failed" }
            eglSurface = EGL14.eglCreateWindowSurface(display, config, surface, intArrayOf(EGL14.EGL_NONE), 0)
            check(eglSurface != EGL14.EGL_NO_SURFACE && EGL14.eglMakeCurrent(display, eglSurface, eglSurface, eglContext)) { "EGL surface creation failed" }
            val vertex = shader(GLES20.GL_VERTEX_SHADER, "attribute vec4 p; attribute vec2 t; varying vec2 uv; void main(){gl_Position=p; uv=t;}")
            var fragment = 0
            try {
                fragment = shader(GLES20.GL_FRAGMENT_SHADER, "precision mediump float; varying vec2 uv; uniform sampler2D s; void main(){gl_FragColor=texture2D(s,uv);}")
                program = GLES20.glCreateProgram()
                GLES20.glAttachShader(program, vertex)
                GLES20.glAttachShader(program, fragment)
                GLES20.glLinkProgram(program)
                val status = IntArray(1)
                GLES20.glGetProgramiv(program, GLES20.GL_LINK_STATUS, status, 0)
                check(status[0] != 0) { GLES20.glGetProgramInfoLog(program) }
            } finally {
                GLES20.glDeleteShader(vertex)
                if (fragment != 0) GLES20.glDeleteShader(fragment)
            }
            val textures = IntArray(1)
            GLES20.glGenTextures(1, textures, 0)
            texture = textures[0]
            check(texture != 0) { "Texture creation failed" }
            GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, texture)
            GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR)
            GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR)
            GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
            GLES20.glTexParameteri(GLES20.GL_TEXTURE_2D, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
        } catch (t: Throwable) {
            close()
            throw t
        }
    }

    fun draw(bitmap: Bitmap, ptsUs: Long) {
        check(EGL14.eglMakeCurrent(display, eglSurface, eglSurface, eglContext)) { "EGL makeCurrent failed" }
        GLES20.glViewport(0, 0, bitmap.width, bitmap.height)
        GLES20.glUseProgram(program)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, texture)
        GLUtils.texImage2D(GLES20.GL_TEXTURE_2D, 0, bitmap, 0)
        val p = GLES20.glGetAttribLocation(program, "p")
        val t = GLES20.glGetAttribLocation(program, "t")
        vertices.position(0)
        GLES20.glVertexAttribPointer(p, 2, GLES20.GL_FLOAT, false, 16, vertices)
        vertices.position(2)
        GLES20.glVertexAttribPointer(t, 2, GLES20.GL_FLOAT, false, 16, vertices)
        GLES20.glEnableVertexAttribArray(p)
        GLES20.glEnableVertexAttribArray(t)
        GLES20.glUniform1i(GLES20.glGetUniformLocation(program, "s"), 0)
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
        check(GLES20.glGetError() == GLES20.GL_NO_ERROR) { "OpenGL rendering failed" }
        check(EGLExt.eglPresentationTimeANDROID(display, eglSurface, ptsUs * 1000L)) { "EGL presentation timestamp failed" }
        check(EGL14.eglSwapBuffers(display, eglSurface)) { "EGL swap failed" }
    }

    fun close() {
        if (display != EGL14.EGL_NO_DISPLAY) {
            if (eglContext != EGL14.EGL_NO_CONTEXT && eglSurface != EGL14.EGL_NO_SURFACE &&
                EGL14.eglMakeCurrent(display, eglSurface, eglSurface, eglContext)) {
                if (texture != 0) GLES20.glDeleteTextures(1, intArrayOf(texture), 0)
                if (program != 0) GLES20.glDeleteProgram(program)
            }
            EGL14.eglMakeCurrent(display, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT)
            if (eglSurface != EGL14.EGL_NO_SURFACE) EGL14.eglDestroySurface(display, eglSurface)
            if (eglContext != EGL14.EGL_NO_CONTEXT) EGL14.eglDestroyContext(display, eglContext)
            EGL14.eglReleaseThread()
            EGL14.eglTerminate(display)
        }
    }

    private fun shader(type: Int, source: String): Int {
        val shader = GLES20.glCreateShader(type)
        GLES20.glShaderSource(shader, source)
        GLES20.glCompileShader(shader)
        val status = IntArray(1)
        GLES20.glGetShaderiv(shader, GLES20.GL_COMPILE_STATUS, status, 0)
        if (status[0] == 0) {
            val message = GLES20.glGetShaderInfoLog(shader)
            GLES20.glDeleteShader(shader)
            throw IllegalStateException(message)
        }
        return shader
    }
}
