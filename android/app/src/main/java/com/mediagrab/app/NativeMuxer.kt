package com.mediagrab.app

import android.media.MediaCodec
import android.media.MediaExtractor
import android.media.MediaFormat
import android.media.MediaMuxer
import java.io.File
import java.nio.ByteBuffer
import javax.crypto.Cipher
import javax.crypto.spec.IvParameterSpec
import javax.crypto.spec.SecretKeySpec

/**
 * Hardware-level zero-dependency Android MediaMuxer + AES-128 helper called from Python (Chaquopy).
 * Used for lossless Bilibili DASH (1080P60/4K) video+audio muxing and HLS (.ts/fMP4) -> MP4 remuxing.
 */
class NativeMuxer {

    fun isAvailable(): Boolean = true

    /** Hardware-accelerated AES-128-CBC decryption for encrypted HLS segments. */
    fun aes128CbcDecrypt(data: ByteArray, key: ByteArray, iv: ByteArray): ByteArray {
        val keySpec = SecretKeySpec(key, "AES")
        val ivSpec = IvParameterSpec(iv)
        return try {
            val cipher = Cipher.getInstance("AES/CBC/PKCS5Padding")
            cipher.init(Cipher.DECRYPT_MODE, keySpec, ivSpec)
            cipher.doFinal(data)
        } catch (_: Exception) {
            val cipher = Cipher.getInstance("AES/CBC/NoPadding")
            cipher.init(Cipher.DECRYPT_MODE, keySpec, ivSpec)
            cipher.doFinal(data)
        }
    }

    private fun pickTrack(extractor: MediaExtractor, mimePrefix: String): Pair<Int, MediaFormat>? {
        val count = extractor.trackCount
        for (i in 0 until count) {
            val fmt = extractor.getTrackFormat(i)
            val mime = fmt.getString(MediaFormat.KEY_MIME).orEmpty()
            if (mime.startsWith(mimePrefix)) {
                return Pair(i, fmt)
            }
        }
        return null
    }

    private fun readMaxInputSize(fmt: MediaFormat, fallback: Int): Int {
        return try {
            if (fmt.containsKey(MediaFormat.KEY_MAX_INPUT_SIZE)) {
                fmt.getInteger(MediaFormat.KEY_MAX_INPUT_SIZE).coerceIn(256 * 1024, 6 * 1024 * 1024)
            } else {
                fallback
            }
        } catch (_: Exception) {
            fallback
        }
    }

    private fun copySingleTrack(
        extractor: MediaExtractor,
        muxer: MediaMuxer,
        muxTrackIdx: Int,
        buffer: ByteBuffer
    ) {
        val info = MediaCodec.BufferInfo()
        var lastPts = -1L
        while (true) {
            buffer.clear()
            val sampleSize = extractor.readSampleData(buffer, 0)
            if (sampleSize < 0) break
            var pts = extractor.sampleTime
            if (pts < 0L) pts = if (lastPts >= 0L) lastPts + 1L else 0L
            if (pts <= lastPts) pts = lastPts + 1L
            lastPts = pts
            val rawFlags = extractor.sampleFlags
            val muxFlags = if ((rawFlags and MediaExtractor.SAMPLE_FLAG_SYNC) != 0) {
                MediaCodec.BUFFER_FLAG_KEY_FRAME
            } else {
                0
            }
            info.offset = 0
            info.size = sampleSize
            info.presentationTimeUs = pts
            info.flags = muxFlags
            buffer.position(0)
            buffer.limit(sampleSize)
            muxer.writeSampleData(muxTrackIdx, buffer, info)
            if (!extractor.advance()) break
        }
    }

    /** Losslessly mux separate video (H.264/HEVC) and audio (AAC) MP4/M4S tracks into a standard MP4. */
    fun muxVideoAndAudio(videoPath: String, audioPath: String, outputPath: String): Boolean {
        val vExt = MediaExtractor()
        val aExt = MediaExtractor()
        var muxer: MediaMuxer? = null
        var started = false
        val outFile = File(outputPath)
        try {
            vExt.setDataSource(videoPath)
            val vPick = pickTrack(vExt, "video/") ?: return false
            vExt.selectTrack(vPick.first)

            aExt.setDataSource(audioPath)
            val aPick = pickTrack(aExt, "audio/")

            val bufSize = maxOf(
                readMaxInputSize(vPick.second, 2 * 1024 * 1024),
                aPick?.let { readMaxInputSize(it.second, 512 * 1024) } ?: (512 * 1024)
            )
            val buffer = ByteBuffer.allocateDirect(bufSize)

            outFile.parentFile?.mkdirs()
            if (outFile.exists()) outFile.delete()
            muxer = MediaMuxer(outputPath, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)
            val vMuxIdx = muxer.addTrack(vPick.second)
            val aMuxIdx = if (aPick != null) {
                aExt.selectTrack(aPick.first)
                muxer.addTrack(aPick.second)
            } else {
                -1
            }

            muxer.start()
            started = true

            copySingleTrack(vExt, muxer, vMuxIdx, buffer)
            if (aMuxIdx >= 0) {
                copySingleTrack(aExt, muxer, aMuxIdx, buffer)
            }

            muxer.stop()
            started = false
            return outFile.isFile && outFile.length() > 1024L
        } catch (_: Exception) {
            try {
                if (outFile.exists()) outFile.delete()
            } catch (_: Exception) {
            }
            return false
        } finally {
            try {
                if (started) muxer?.stop()
            } catch (_: Exception) {
            }
            try {
                muxer?.release()
            } catch (_: Exception) {
            }
            try {
                vExt.release()
            } catch (_: Exception) {
            }
            try {
                aExt.release()
            } catch (_: Exception) {
            }
        }
    }

    /** Losslessly remux an MPEG-TS (.ts) or fragmented MP4 file into a standard gallery-ready MP4. */
    fun remuxToMp4(inputPath: String, outputPath: String): Boolean {
        val extractor = MediaExtractor()
        var muxer: MediaMuxer? = null
        var started = false
        val outFile = File(outputPath)
        try {
            extractor.setDataSource(inputPath)
            val trackMap = HashMap<Int, Int>()
            val lastPtsMap = HashMap<Int, Long>()
            var bufSize = 2 * 1024 * 1024
            var hasVideo = false

            outFile.parentFile?.mkdirs()
            if (outFile.exists()) outFile.delete()
            muxer = MediaMuxer(outputPath, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)

            for (i in 0 until extractor.trackCount) {
                val fmt = extractor.getTrackFormat(i)
                val mime = fmt.getString(MediaFormat.KEY_MIME).orEmpty()
                if (mime.startsWith("video/") || mime.startsWith("audio/")) {
                    try {
                        val muxIdx = muxer.addTrack(fmt)
                        extractor.selectTrack(i)
                        trackMap[i] = muxIdx
                        lastPtsMap[i] = -1L
                        bufSize = maxOf(bufSize, readMaxInputSize(fmt, 2 * 1024 * 1024))
                        if (mime.startsWith("video/")) hasVideo = true
                    } catch (_: Exception) {
                    }
                }
            }
            if (!hasVideo || trackMap.isEmpty()) {
                return false
            }

            val buffer = ByteBuffer.allocateDirect(bufSize)
            val info = MediaCodec.BufferInfo()
            muxer.start()
            started = true

            while (true) {
                val srcTrack = extractor.sampleTrackIndex
                if (srcTrack < 0) break
                val dstTrack = trackMap[srcTrack]
                if (dstTrack == null) {
                    if (!extractor.advance()) break
                    continue
                }
                buffer.clear()
                val sampleSize = extractor.readSampleData(buffer, 0)
                if (sampleSize < 0) break
                val prevPts = lastPtsMap[srcTrack] ?: -1L
                var pts = extractor.sampleTime
                if (pts < 0L) pts = if (prevPts >= 0L) prevPts + 1L else 0L
                if (pts <= prevPts) pts = prevPts + 1L
                lastPtsMap[srcTrack] = pts

                val rawFlags = extractor.sampleFlags
                info.offset = 0
                info.size = sampleSize
                info.presentationTimeUs = pts
                info.flags = if ((rawFlags and MediaExtractor.SAMPLE_FLAG_SYNC) != 0) {
                    MediaCodec.BUFFER_FLAG_KEY_FRAME
                } else {
                    0
                }
                buffer.position(0)
                buffer.limit(sampleSize)
                muxer.writeSampleData(dstTrack, buffer, info)
                if (!extractor.advance()) break
            }

            muxer.stop()
            started = false
            return outFile.isFile && outFile.length() > 1024L
        } catch (_: Exception) {
            try {
                if (outFile.exists()) outFile.delete()
            } catch (_: Exception) {
            }
            return false
        } finally {
            try {
                if (started) muxer?.stop()
            } catch (_: Exception) {
            }
            try {
                muxer?.release()
            } catch (_: Exception) {
            }
            try {
                extractor.release()
            } catch (_: Exception) {
            }
        }
    }
}
