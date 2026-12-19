#ifndef MEETING_SDK_LINUX_SAMPLE_ZOOM_H
#define MEETING_SDK_LINUX_SAMPLE_ZOOM_H

#include <iostream>
#include <chrono>
#include <map>
#include <mutex>
#include <optional>
#include <string>
#include <sstream>

#include <jwt-cpp/jwt.h>

#include "Config.h"
#include "util/Singleton.h"
#include "util/Log.h"


#include "zoom_sdk.h"
#include "rawdata/zoom_rawdata_api.h"
#include "rawdata/rawdata_renderer_interface.h"

#include "meeting_service_components/meeting_audio_interface.h"
#include "meeting_service_components/meeting_chat_interface.h"
#include "meeting_service_components/meeting_participants_ctrl_interface.h"
#include "meeting_service_components/meeting_sharing_interface.h"
#include "meeting_service_components/meeting_video_interface.h"
#include "setting_service_interface.h"

#include "events/AuthServiceEvent.h"
#include "events/MeetingServiceEvent.h"
#include "events/MeetingReminderEvent.h"
#include "events/MeetingRecordingCtrlEvent.h"

#include "raw_record/VideoFrameDelegate.h"
#include "raw_record/ZoomSDKRendererDelegate.h"
#include "raw_record/ZoomSDKAudioRawDataDelegate.h"

#include "raw_send/ZoomSDKVideoSource.h"
#include "raw_send/ZoomSDKVirtualAudioMic.h"

using namespace std;
using namespace jwt;
using namespace ZOOMSDK;

typedef chrono::time_point<chrono::system_clock> time_point;

class Zoom : public Singleton<Zoom> {

    friend class Singleton<Zoom>;

    Config m_config;

    string m_jwt;

    time_point m_iat;
    time_point m_exp;

    IMeetingService* m_meetingService;
    ISettingService* m_settingService;
    IAuthService* m_authService;

    IZoomSDKRenderer* m_videoHelper = nullptr;
    ZoomSDKRendererDelegate* m_renderDelegate = nullptr;

    struct VideoSub {
        IZoomSDKRenderer* renderer = nullptr;
        VideoFrameDelegate* delegate = nullptr;
        uint32_t subscribeId = 0;
    };
    bool m_videoSubscribed = false;
    bool m_videoEventsRegistered = false;
    std::map<uint32_t, VideoSub> m_cameraSubs;
    std::optional<VideoSub> m_shareSub;
    uint32_t m_shareUserId = 0;

    void syncCameraSubscriptions();
    void syncShareSubscription();
    void subscribeShareSource(uint32_t userId, uint32_t shareSourceId);
    void clearShareSubscription();
    void clearAllVideoSubscriptions();
    void onUserVideoStatusChanged(uint32_t userId, VideoStatus status);
    void onSharingStatusChanged(ZoomSDKSharingSourceInfo info);

    IZoomSDKAudioRawDataHelper* m_audioHelper = nullptr;
    ZoomSDKAudioRawDataDelegate* m_audioSource = nullptr;
    std::mutex m_micMutex;
    ZoomSDKVirtualAudioMic* m_virtualMic = nullptr;
    bool m_externalAudioRegistered = false;
    bool m_wantUnmuted = false;

    ZoomSDKVideoSource* m_videoSource;

    SDKError createServices();
    void generateJWT(const string& key, const string& secret);

    /**
     * Callback fired when the SDK authenticates the credentials
    */
    function<void()> onAuth = [&]() {
        auto e = isMeetingStart() ? start() : join();
        string action = isMeetingStart() ? "start" : "join";
        
        if(hasError(e, action + " a meeting")) exit(e);
    };

    /**
     * Callback fires when the app joins the meeting
    */
    function<void()> onJoin = [&]() {
        auto* reminderController = m_meetingService->GetMeetingReminderController();
        reminderController->SetEvent(new MeetingReminderEvent());

        if (!m_config.useRawRecording())  
            return;


        function<void(bool)> onRecordingPrivilegeChanged = [&](bool canRec) {
            if (!canRec) {
                Log::error("Failed to get recording privilege");
                return;
            }

            startRawRecording();
        };

        auto recCtl = m_meetingService->GetMeetingRecordingController();
        auto recordingEvent = new MeetingRecordingCtrlEvent(onRecordingPrivilegeChanged);
        recCtl->SetEvent(recordingEvent);

        SDKError err = recCtl->CanStartRawRecording();

        if (hasError(err)) {
            Log::info("requesting local recording privilege");
            recCtl->RequestLocalRecordingPrivilege();
        } else {
            startRawRecording();
        }
    };

public:
    Zoom() {};
    SDKError init();
    SDKError auth();
    SDKError config(int ac, char** av);

    SDKError join();
    SDKError start();
    SDKError leave();

    SDKError clean();

    SDKError startRawRecording();
    SDKError stopRawRecording();

    bool isMeetingStart();

    const Config& settings() const { return m_config; }
    void connectSidecar();
    SDKError sendChat(const string& text);
    SDKError setMicMuted(bool muted);
    void setVideoSubscribed(bool enabled);

    static bool hasError(SDKError e, const string& action="");

};

#endif //MEETING_SDK_LINUX_SAMPLE_ZOOM_H
