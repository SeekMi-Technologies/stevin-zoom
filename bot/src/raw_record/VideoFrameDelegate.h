#pragma once

// Throttled Zoom SDK raw video/screen-share renderer that JPEG-encodes frames
// and sends them to the sidecar over BotLink ('V' frames).

#include <chrono>
#include <cstdint>
#include <vector>

#include <opencv2/imgcodecs.hpp>
#include <opencv2/imgproc.hpp>

#include "rawdata/rawdata_renderer_interface.h"
#include "zoom_sdk_raw_data_def.h"

#include "../BotLink.h"

class VideoFrameDelegate : public ZOOMSDK::IZoomSDKRendererDelegate {
    uint32_t m_userId;
    uint8_t m_kind;  // 0 = camera, 1 = screen share
    int m_maxWidth;
    int m_minIntervalMs;
    int m_jpegQuality;
    std::chrono::steady_clock::time_point m_lastSent{};
    bool m_hasSent = false;

public:
    VideoFrameDelegate(
        uint32_t userId,
        uint8_t kind,
        int maxWidth = 480,
        int minIntervalMs = 500,
        int jpegQuality = 75)
        : m_userId(userId),
          m_kind(kind),
          m_maxWidth(maxWidth),
          m_minIntervalMs(minIntervalMs),
          m_jpegQuality(jpegQuality) {}

    void onRendererBeDestroyed() override {}

    void onRawDataStatusChanged(RawDataStatus status) override {
        if (status == RawData_Off) {
            BotLink::instance().event({
                {"type", picojson::value(std::string("video_off"))},
                {"user_id", picojson::value(static_cast<double>(m_userId))},
                {"kind", picojson::value(static_cast<double>(m_kind))},
            });
        }
    }

    void onRawDataFrameReceived(YUVRawDataI420* data) override {
        if (!data || !data->GetBuffer()) return;
        const auto w = static_cast<int>(data->GetStreamWidth());
        const auto h = static_cast<int>(data->GetStreamHeight());
        if (w <= 0 || h <= 0) return;

        const auto now = std::chrono::steady_clock::now();
        if (m_hasSent) {
            const auto elapsed =
                std::chrono::duration_cast<std::chrono::milliseconds>(now - m_lastSent).count();
            if (elapsed < m_minIntervalMs) return;
        }

        const unsigned int expectedLen = static_cast<unsigned int>(w) * static_cast<unsigned int>(h) * 3 / 2;
        if (data->GetBufferLen() < expectedLen) return;

        m_lastSent = now;
        m_hasSent = true;

        cv::Mat i420(h * 3 / 2, w, CV_8UC1, reinterpret_cast<unsigned char*>(data->GetBuffer()));
        cv::Mat bgr;
        cv::cvtColor(i420, bgr, cv::COLOR_YUV2BGR_I420);

        const auto rot = data->GetRotation();
        if (rot == 90) {
            cv::rotate(bgr, bgr, cv::ROTATE_90_CLOCKWISE);
        } else if (rot == 180) {
            cv::rotate(bgr, bgr, cv::ROTATE_180);
        } else if (rot == 270) {
            cv::rotate(bgr, bgr, cv::ROTATE_90_COUNTERCLOCKWISE);
        }

        if (bgr.cols > m_maxWidth) {
            const int newH = std::max(2, (bgr.rows * m_maxWidth / bgr.cols) & ~1);
            cv::resize(bgr, bgr, cv::Size(m_maxWidth, newH), 0, 0, cv::INTER_AREA);
        }

        std::vector<unsigned char> encoded;
        if (!cv::imencode(".jpg", bgr, encoded, {cv::IMWRITE_JPEG_QUALITY, m_jpegQuality})) return;
        if (encoded.empty() || encoded.size() > ((1u << 20) - 16)) return;

        BotLink::instance().video(
            m_userId,
            m_kind,
            reinterpret_cast<const char*>(encoded.data()),
            encoded.size());
    }
};
