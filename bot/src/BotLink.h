#pragma once

// Connection to the sidecar over one Unix socket. Frames are documented in
// src/stevin_zoom/botlink.py: 1 byte kind, 4 bytes big-endian length, payload.

#include <arpa/inet.h>
#include <cstdint>
#include <cstring>
#include <functional>
#include <mutex>
#include <string>
#include <sys/socket.h>
#include <sys/un.h>
#include <thread>
#include <unistd.h>
#include <vector>

#include <glib.h>
#include <picojson/picojson.h>

class BotLink {
    int m_fd = -1;
    std::mutex m_write;
    std::function<void(const picojson::object&)> m_onCommand;
    std::function<void(const char*, size_t)> m_onAudioOut;
    std::function<void(int, int, const char*, size_t)> m_onVideoOut;

    bool writeAll(const char* data, size_t length) {
        while (length > 0) {
            auto sent = ::send(m_fd, data, length, MSG_NOSIGNAL);
            if (sent <= 0) return false;
            data += sent;
            length -= static_cast<size_t>(sent);
        }
        return true;
    }

    bool readAll(char* data, size_t length) {
        while (length > 0) {
            auto count = ::recv(m_fd, data, length, 0);
            if (count <= 0) return false;
            data += count;
            length -= static_cast<size_t>(count);
        }
        return true;
    }

    void frame(char kind, const char* head, size_t headLength, const char* body, size_t bodyLength) {
        if (m_fd < 0) return;
        char header[5];
        header[0] = kind;
        uint32_t length = htonl(static_cast<uint32_t>(headLength + bodyLength));
        std::memcpy(header + 1, &length, 4);
        std::lock_guard lock(m_write);
        // A partial frame would corrupt the stream, so a failed write ends the link.
        if (!writeAll(header, 5) || !writeAll(head, headLength) || !writeAll(body, bodyLength)) {
            ::close(m_fd);
            m_fd = -1;
        }
    }

    struct Pending {
        BotLink* link;
        picojson::object command;
    };

    // SDK calls must run on the glib main thread, so commands are handed over to it.
    void readLoop() {
        for (;;) {
            char header[5];
            if (!readAll(header, 5)) break;
            uint32_t length;
            std::memcpy(&length, header + 1, 4);
            length = ntohl(length);
            if (length > (1u << 20)) break;
            std::string payload(length, '\0');
            if (!readAll(payload.data(), length)) break;
            if (header[0] == 'O') {
                if (m_onAudioOut) m_onAudioOut(payload.data(), payload.size());
                continue;
            }
            if (header[0] == 'V') {
                if (m_onVideoOut && payload.size() >= 4) {
                    uint16_t width = 0;
                    uint16_t height = 0;
                    std::memcpy(&width, payload.data(), 2);
                    std::memcpy(&height, payload.data() + 2, 2);
                    m_onVideoOut(
                        ntohs(width), ntohs(height), payload.data() + 4, payload.size() - 4);
                }
                continue;
            }
            picojson::value value;
            if (header[0] != 'J' || !picojson::parse(value, payload).empty() ||
                !value.is<picojson::object>())
                continue;
            g_idle_add([](gpointer context) -> gboolean {
                auto* pending = static_cast<Pending*>(context);
                if (pending->link->m_onCommand) pending->link->m_onCommand(pending->command);
                delete pending;
                return G_SOURCE_REMOVE;
            }, new Pending{this, value.get<picojson::object>()});
        }
        // The sidecar is gone: nothing is recording, so leave the meeting.
        g_idle_add([](gpointer context) -> gboolean {
            auto* link = static_cast<BotLink*>(context);
            if (link->m_onCommand)
                link->m_onCommand({{"type", picojson::value(std::string("leave"))}});
            return G_SOURCE_REMOVE;
        }, this);
    }

public:
    static BotLink& instance() {
        static auto* link = new BotLink();
        return *link;
    }

    bool connect(const std::string& path) {
        int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
        if (fd < 0) return false;
        sockaddr_un address{};
        address.sun_family = AF_UNIX;
        if (path.size() >= sizeof(address.sun_path)) return false;
        std::strncpy(address.sun_path, path.c_str(), sizeof(address.sun_path) - 1);
        if (::connect(fd, reinterpret_cast<sockaddr*>(&address), sizeof(address)) != 0) {
            ::close(fd);
            return false;
        }
        m_fd = fd;
        std::thread(&BotLink::readLoop, this).detach();
        return true;
    }

    void onCommand(std::function<void(const picojson::object&)> handler) {
        m_onCommand = std::move(handler);
    }

    void onAudioOut(std::function<void(const char*, size_t)> handler) {
        m_onAudioOut = std::move(handler);
    }

    void onVideoOut(std::function<void(int, int, const char*, size_t)> handler) {
        m_onVideoOut = std::move(handler);
    }

    void event(const picojson::object& value) {
        auto text = picojson::value(value).serialize();
        frame('J', text.data(), text.size(), nullptr, 0);
    }

    void event(const std::string& type) {
        event({{"type", picojson::value(type)}});
    }

    void audio(uint32_t userId, const char* pcm, size_t length) {
        uint32_t id = htonl(userId);
        frame('A', reinterpret_cast<const char*>(&id), 4, pcm, length);
    }
};
