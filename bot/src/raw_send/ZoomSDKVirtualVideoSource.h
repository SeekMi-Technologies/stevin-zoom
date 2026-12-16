#pragma once

// Virtual camera fed with raw I420 frames from the sidecar over BotLink ('V' frames).
// Latest-frame-wins so the virtual camera never builds up stale video lag.

#include <algorithm>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstring>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "rawdata/rawdata_video_source_helper_interface.h"
#include "../util/Log.h"

class ZoomSDKVirtualVideoSource : public ZOOMSDK::IZoomSDKVideoSource {
    std::mutex m_mutex;
    std::mutex m_sendMutex;
    std::condition_variable m_cv;
    ZOOMSDK::IZoomSDKVideoSender* m_sender = nullptr;
    bool m_sending = false;
    bool m_stop = false;
    std::vector<char> m_latestFrame;
    int m_width = 0;
    int m_height = 0;
    int m_targetWidth = 640;
    int m_targetHeight = 360;
    uint64_t m_frameSeq = 0;
    std::thread m_thread;

    // Nearest-neighbor scale I420 (preserving aspect ratio with dark letterbox if needed)
    // so pixel art stays razor-sharp at whatever resolution Zoom negotiates (e.g. 320x180, 640x360, 1280x720).
    static void scaleI420(
        const std::vector<char>& src, int sw, int sh,
        std::vector<char>& dst, int dw, int dh) {
        size_t dstY = static_cast<size_t>(dw) * static_cast<size_t>(dh);
        size_t dstUV = (static_cast<size_t>(dw) / 2) * (static_cast<size_t>(dh) / 2);
        dst.resize(dstY + 2 * dstUV);

        // Compute aspect-preserving fit rectangle (even dimensions for I420 chroma alignment).
        int fitW = dw;
        int fitH = dh;
        if (sw * dh > dw * sh) {
            fitH = std::max(2, (dw * sh / sw) & ~1);
        } else if (sw * dh < dw * sh) {
            fitW = std::max(2, (dh * sw / sh) & ~1);
        }
        int offX = ((dw - fitW) / 2) & ~1;
        int offY = ((dh - fitH) / 2) & ~1;

        if (fitW != dw || fitH != dh) {
            std::memset(dst.data(), 18, dstY);
            std::memset(dst.data() + dstY, 136, dstUV);
            std::memset(dst.data() + dstY + dstUV, 126, dstUV);
        }

        const char* srcY = src.data();
        const char* srcU = srcY + static_cast<size_t>(sw) * static_cast<size_t>(sh);
        const char* srcV = srcU + (static_cast<size_t>(sw) / 2) * (static_cast<size_t>(sh) / 2);

        char* outY = dst.data();
        char* outU = outY + dstY;
        char* outV = outU + dstUV;

        for (int y = 0; y < fitH; ++y) {
            int sy = y * sh / fitH;
            const char* sRow = srcY + static_cast<size_t>(sy) * static_cast<size_t>(sw);
            char* dRow = outY + static_cast<size_t>(offY + y) * static_cast<size_t>(dw) + offX;
            for (int x = 0; x < fitW; ++x) {
                dRow[x] = sRow[x * sw / fitW];
            }
        }

        int sw2 = sw / 2, sh2 = sh / 2;
        int dw2 = dw / 2;
        int fitW2 = fitW / 2, fitH2 = fitH / 2;
        int offX2 = offX / 2, offY2 = offY / 2;
        for (int y = 0; y < fitH2; ++y) {
            int sy = y * sh2 / fitH2;
            const char* sRowU = srcU + static_cast<size_t>(sy) * static_cast<size_t>(sw2);
            const char* sRowV = srcV + static_cast<size_t>(sy) * static_cast<size_t>(sw2);
            char* dRowU = outU + static_cast<size_t>(offY2 + y) * static_cast<size_t>(dw2) + offX2;
            char* dRowV = outV + static_cast<size_t>(offY2 + y) * static_cast<size_t>(dw2) + offX2;
            for (int x = 0; x < fitW2; ++x) {
                int sx = x * sw2 / fitW2;
                dRowU[x] = sRowU[sx];
                dRowV[x] = sRowV[sx];
            }
        }
    }

    void sendLoop() {
        using namespace std::chrono;
        std::vector<char> frame;
        std::vector<char> scaled;
        uint64_t lastSentSeq = 0;
        uint64_t sentFrames = 0;
        for (;;) {
            int w = 0;
            int h = 0;
            int tw = 0;
            int th = 0;
            {
                std::unique_lock lock(m_mutex);
                // Wake on a fresh frame, or refresh the last frame every ~100 ms so Zoom
                // keeps the video stream alive even if the scene is momentarily static.
                m_cv.wait_for(lock, milliseconds(100), [&] {
                    return m_stop ||
                           (m_sending && m_sender && !m_latestFrame.empty() && m_frameSeq != lastSentSeq);
                });
                if (m_stop) return;
                if (!m_sending || !m_sender || m_latestFrame.empty()) continue;
                w = m_width;
                h = m_height;
                tw = m_targetWidth;
                th = m_targetHeight;
                frame = m_latestFrame;
                lastSentSeq = m_frameSeq;
            }

            std::vector<char>* toSend = &frame;
            int sendW = w;
            int sendH = h;
            if (tw > 0 && th > 0 && (tw != w || th != h)) {
                scaleI420(frame, w, h, scaled, tw, th);
                toSend = &scaled;
                sendW = tw;
                sendH = th;
            }

            ZOOMSDK::SDKError err = ZOOMSDK::SDKERR_SUCCESS;
            {
                std::lock_guard sendLock(m_sendMutex);
                ZOOMSDK::IZoomSDKVideoSender* sender = nullptr;
                {
                    std::lock_guard lock(m_mutex);
                    if (m_stop || !m_sending || !m_sender) continue;
                    sender = m_sender;
                }
                err = sender->sendVideoFrame(
                    toSend->data(), sendW, sendH, static_cast<int>(toSend->size()), 0);
            }
            if (err != ZOOMSDK::SDKERR_SUCCESS) {
                static int loggedErrors = 0;
                if (loggedErrors < 10) {
                    Log::error("virtual camera send failed with status " + std::to_string(err));
                    ++loggedErrors;
                }
            } else if (++sentFrames == 1 || sentFrames % 150 == 0) {
                Log::info("virtual camera sent " + std::to_string(sentFrames) + " frames");
            }
        }
    }

public:
    ZoomSDKVirtualVideoSource() : m_thread(&ZoomSDKVirtualVideoSource::sendLoop, this) {}

    ~ZoomSDKVirtualVideoSource() override {
        stop();
    }

    void stop() {
        {
            std::lock_guard sendLock(m_sendMutex);
            std::lock_guard lock(m_mutex);
            m_stop = true;
            m_sending = false;
            m_sender = nullptr;
        }
        m_cv.notify_all();
        if (m_thread.joinable()) m_thread.join();
    }

    void onInitialize(
        ZOOMSDK::IZoomSDKVideoSender* sender,
        ZOOMSDK::IList<ZOOMSDK::VideoSourceCapability>* /*support_cap_list*/,
        ZOOMSDK::VideoSourceCapability& suggest_cap) override {
        {
            std::lock_guard lock(m_mutex);
            m_sender = sender;
        }
        suggest_cap = ZOOMSDK::VideoSourceCapability(640, 360, 15);
        Log::info("virtual camera initialized (640x360@15)");
    }

    void onPropertyChange(
        ZOOMSDK::IList<ZOOMSDK::VideoSourceCapability>* /*support_cap_list*/,
        ZOOMSDK::VideoSourceCapability suggest_cap) override {
        if (suggest_cap.width > 0 && suggest_cap.height > 0) {
            std::lock_guard lock(m_mutex);
            m_targetWidth = static_cast<int>(suggest_cap.width) & ~1;
            m_targetHeight = static_cast<int>(suggest_cap.height) & ~1;
        }
        Log::info(
            "virtual camera property change: " + std::to_string(suggest_cap.width) + "x" +
            std::to_string(suggest_cap.height) + "@" + std::to_string(suggest_cap.frame));
    }

    void onStartSend() override {
        {
            std::lock_guard lock(m_mutex);
            m_sending = true;
        }
        m_cv.notify_all();
        Log::info("virtual camera ready to send");
    }

    void onStopSend() override {
        std::lock_guard sendLock(m_sendMutex);
        std::lock_guard lock(m_mutex);
        m_sending = false;
        Log::info("virtual camera stopped");
    }

    void onUninitialized() override {
        std::lock_guard sendLock(m_sendMutex);
        std::lock_guard lock(m_mutex);
        m_sending = false;
        m_sender = nullptr;
        Log::info("virtual camera uninitialized");
    }

    void pushFrame(int width, int height, const char* i420, size_t len) {
        if (width <= 0 || height <= 0 || (width & 1) || (height & 1)) return;
        size_t expected = static_cast<size_t>(width) * static_cast<size_t>(height) * 3 / 2;
        if (len != expected) return;
        {
            std::lock_guard lock(m_mutex);
            m_width = width;
            m_height = height;
            m_latestFrame.assign(i420, i420 + len);
            ++m_frameSeq;
        }
        m_cv.notify_one();
    }

    void clear() {
        std::lock_guard lock(m_mutex);
        m_latestFrame.clear();
    }
};
