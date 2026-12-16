#pragma once

// Paced virtual-mic audio sender for the Zoom Meeting SDK (16 kHz mono PCM16, 20 ms chunks).

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstring>
#include <deque>
#include <mutex>
#include <thread>
#include <vector>

#include "rawdata/rawdata_audio_helper_interface.h"
#include "../util/Log.h"

class ZoomSDKVirtualAudioMic : public ZOOMSDK::IZoomSDKVirtualAudioMicEvent {
    static constexpr int kSampleRate = 16000;
    static constexpr size_t kChunkBytes = 640;  // 20 ms of 16 kHz mono PCM16
    static constexpr size_t kSilenceTrimBytes = kSampleRate * 2 / 10;  // trim leading silence above 100 ms
    static constexpr size_t kMaxBufferBytes = kSampleRate * 2 * 30;  // hard cap at 30 s so speech bursts are never clipped

    static bool isSilentFront(const std::deque<char>& buf) {
        if (buf.size() < kChunkBytes) return false;
        for (size_t i = 0; i < kChunkBytes; i += 2) {
            int16_t sample = static_cast<int16_t>(
                static_cast<uint8_t>(buf[i]) | (static_cast<uint16_t>(static_cast<uint8_t>(buf[i + 1])) << 8));
            if (sample > 16 || sample < -16) return false;
        }
        return true;
    }

    std::mutex m_mutex;
    std::condition_variable m_cv;
    std::deque<char> m_buffer;
    ZOOMSDK::IZoomSDKAudioRawDataSender* m_sender = nullptr;
    bool m_sending = false;
    bool m_stop = false;
    std::thread m_thread;

    void sendLoop() {
        using namespace std::chrono;
        std::vector<char> chunk(kChunkBytes);
        auto nextTick = steady_clock::now();
        for (;;) {
            ZOOMSDK::IZoomSDKAudioRawDataSender* sender = nullptr;
            {
                std::unique_lock lock(m_mutex);
                m_cv.wait(lock, [&] {
                    return m_stop || (m_sending && m_sender && !m_buffer.empty());
                });
                if (m_stop) return;
                sender = m_sender;
                size_t take = std::min(kChunkBytes, m_buffer.size());
                for (size_t i = 0; i < take; ++i) {
                    chunk[i] = m_buffer.front();
                    m_buffer.pop_front();
                }
                if (take < kChunkBytes) {
                    std::memset(chunk.data() + take, 0, kChunkBytes - take);
                }
            }

            auto now = steady_clock::now();
            if (nextTick < now - milliseconds(60)) nextTick = now;
            if (now < nextTick) std::this_thread::sleep_until(nextTick);
            nextTick += milliseconds(20);

            auto err = sender->send(
                chunk.data(), static_cast<unsigned int>(kChunkBytes), kSampleRate,
                ZOOMSDK::ZoomSDKAudioChannel_Mono);
            if (err == ZOOMSDK::SDKERR_TOO_FREQUENT_CALL) {
                std::this_thread::sleep_for(milliseconds(10));
                err = sender->send(
                    chunk.data(), static_cast<unsigned int>(kChunkBytes), kSampleRate,
                    ZOOMSDK::ZoomSDKAudioChannel_Mono);
            }
            if (err != ZOOMSDK::SDKERR_SUCCESS) {
                static int loggedErrors = 0;
                if (loggedErrors < 10) {
                    Log::error("virtual mic send failed with status " + std::to_string(err));
                    ++loggedErrors;
                }
            } else {
                static uint64_t sentChunks = 0;
                if (++sentChunks == 1 || sentChunks % 250 == 0) {
                    Log::info("virtual mic sent " + std::to_string(sentChunks) + " chunks");
                }
            }
        }
    }

public:
    ZoomSDKVirtualAudioMic() : m_thread(&ZoomSDKVirtualAudioMic::sendLoop, this) {}

    ~ZoomSDKVirtualAudioMic() override {
        {
            std::lock_guard lock(m_mutex);
            m_stop = true;
            m_sending = false;
            m_sender = nullptr;
        }
        m_cv.notify_all();
        if (m_thread.joinable()) m_thread.join();
    }

    void onMicInitialize(ZOOMSDK::IZoomSDKAudioRawDataSender* pSender) override {
        std::lock_guard lock(m_mutex);
        m_sender = pSender;
        Log::info("virtual mic initialized");
    }

    void onMicStartSend() override {
        {
            std::lock_guard lock(m_mutex);
            m_sending = true;
        }
        m_cv.notify_all();
        Log::info("virtual mic ready to send");
    }

    void onMicStopSend() override {
        std::lock_guard lock(m_mutex);
        m_sending = false;
        Log::info("virtual mic stopped");
    }

    void onMicUninitialized() override {
        std::lock_guard lock(m_mutex);
        m_sending = false;
        m_sender = nullptr;
        m_buffer.clear();
        Log::info("virtual mic uninitialized");
    }

    void push(const char* data, size_t length) {
        if (!data || length == 0) return;
        size_t even = length & ~size_t(1);
        if (even == 0) return;
        {
            std::lock_guard lock(m_mutex);
            if (m_buffer.size() + even > kMaxBufferBytes) {
                size_t drop = (m_buffer.size() + even) - kMaxBufferBytes;
                drop = (drop + 1) & ~size_t(1);
                while (drop > 0 && !m_buffer.empty()) {
                    m_buffer.pop_front();
                    --drop;
                }
            }
            m_buffer.insert(m_buffer.end(), data, data + even);
            while (m_buffer.size() > kSilenceTrimBytes + kChunkBytes && isSilentFront(m_buffer)) {
                m_buffer.erase(m_buffer.begin(), m_buffer.begin() + static_cast<std::ptrdiff_t>(kChunkBytes));
            }
        }
        m_cv.notify_one();
    }

    void clear() {
        std::lock_guard lock(m_mutex);
        m_buffer.clear();
    }
};
