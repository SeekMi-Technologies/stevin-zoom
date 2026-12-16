#pragma once

// Virtual camera fed with raw I420 frames from the sidecar over BotLink ('V' frames).
// Latest-frame-wins so the virtual camera never builds up stale video lag.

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
    uint64_t m_frameSeq = 0;
    std::thread m_thread;

    void sendLoop() {
        using namespace std::chrono;
        std::vector<char> frame;
        uint64_t lastSentSeq = 0;
        uint64_t sentFrames = 0;
        for (;;) {
            int w = 0;
            int h = 0;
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
                frame = m_latestFrame;
                lastSentSeq = m_frameSeq;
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
                    frame.data(), w, h, static_cast<int>(frame.size()), 0);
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
