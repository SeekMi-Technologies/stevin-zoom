#include <glib.h>
#include "Zoom.h"
#include "BotLink.h"
#include "events/MeetingEvents.h"

SDKError Zoom::config(int ac, char** av) {
    auto status = m_config.read(ac, av);
    if (status) {
        Log::error("failed to read configuration");
        return SDKERR_INTERNAL_ERROR;
    }

    return SDKERR_SUCCESS;
}

SDKError Zoom::init() { 
    InitParam initParam;

    auto host = m_config.zoomHost().c_str();

    initParam.strWebDomain = host;
    initParam.strSupportUrl = host;

    initParam.emLanguageID = LANGUAGE_English;

    initParam.enableLogByDefault = true;
    initParam.enableGenerateDump = true;

    auto err = InitSDK(initParam);
    if (hasError(err)) {
        Log::error("InitSDK failed");
        return err;
    }

    return createServices();
}

SDKError Zoom::createServices() {
    auto err = CreateMeetingService(&m_meetingService);
    if (hasError(err)) return err;

    err = CreateSettingService(&m_settingService);
    if (hasError(err)) return err;

    auto meetingServiceEvent = new MeetingServiceEvent();
    meetingServiceEvent->setOnMeetingJoin(onJoin);
    meetingServiceEvent->setOnMeetingEnd([]() {
        BotLink::instance().event("left");
        exit(0);
    });

    err = m_meetingService->SetEvent(meetingServiceEvent);
    if (hasError(err)) return err;

    return CreateAuthService(&m_authService);
}

SDKError Zoom::auth() {
    SDKError err{SDKERR_UNINITIALIZE};

    auto id = m_config.clientId();
    auto secret = m_config.clientSecret();

    if (id.empty()) {
        Log::error("Client ID cannot be blank");
        return err;
    }


    if (secret.empty()) {
        Log::error("Client Secret cannot be blank");
        return err;
    }

    err = m_authService->SetEvent(new AuthServiceEvent(onAuth));
    if (hasError(err)) return err;

    generateJWT(m_config.clientId(), m_config.clientSecret());

    AuthContext ctx;
    ctx.jwt_token =  m_jwt.c_str();

    return m_authService->SDKAuth(ctx);
}

void Zoom::generateJWT(const string& key, const string& secret) {

    m_iat = std::chrono::system_clock::now();
    m_exp = m_iat + std::chrono::hours{24};

    m_jwt = jwt::create()
            .set_type("JWT")
            .set_issued_at(m_iat)
            .set_expires_at(m_exp)
            .set_payload_claim("appKey", claim(key))
            .set_payload_claim("tokenExp", claim(m_exp))
            .sign(algorithm::hs256{secret});
}

SDKError Zoom::join() {
    SDKError err{SDKERR_UNINITIALIZE};

    auto mid = m_config.meetingId();
    auto password = m_config.password();
    auto displayName = m_config.displayName();


    if (mid.empty()) {
        Log::error("Meeting ID cannot be blank");
        return err;
    }

    if (displayName.empty()) {
        Log::error("Display Name cannot be blank");
        return err;
    }

    auto meetingNumber = stoull(mid);
    auto userName = displayName.c_str();
    auto psw = password.c_str();

    JoinParam joinParam;
    joinParam.userType = ZOOM_SDK_NAMESPACE::SDK_UT_WITHOUT_LOGIN;

    JoinParam4WithoutLogin& param = joinParam.param.withoutloginuserJoin;

    param.meetingNumber = meetingNumber;
    param.userName = userName;
    param.psw = psw;
    param.vanityID = nullptr;
    param.customer_key = nullptr;
    param.webinarToken = nullptr;
    param.isVideoOff = false;
    param.isAudioOff = false;

    if (!m_config.zak().empty()) {
        Log::success("used ZAK token");
        param.userZAK = m_config.zak().c_str();
    }

    if (!m_config.joinToken().empty()) {
        Log::success("used App Privilege token");
        param.app_privilege_token = m_config.joinToken().c_str();
    }

    if (!m_config.onBehalfToken().empty()) {
        Log::success("used On Behalf Token");
        param.onBehalfToken = m_config.onBehalfToken().c_str();
    }

    if (m_config.useRawAudio()) {
        auto* audioSettings = m_settingService->GetAudioSettings();
        if (!audioSettings) return SDKERR_INTERNAL_ERROR;

        audioSettings->EnableAutoJoinAudio(true);
    }

    return m_meetingService->Join(joinParam);
}

SDKError Zoom::start() {
    SDKError err;

    StartParam startParam;
    startParam.userType = SDK_UT_NORMALUSER;

    StartParam4NormalUser  normalUser;
    normalUser.vanityID = nullptr;
    normalUser.customer_key = nullptr;
    normalUser.isAudioOff = false;
    normalUser.isVideoOff = false;

    err = m_meetingService->Start(startParam);
    hasError(err, "start meeting");

    return err;
}

SDKError Zoom::leave() {
    if (!m_meetingService) 
        return SDKERR_UNINITIALIZE;

    auto status = m_meetingService->GetMeetingStatus();
    if (status == MEETING_STATUS_IDLE)
        return SDKERR_WRONG_USAGE;

    return  m_meetingService->Leave(LEAVE_MEETING);
}

SDKError Zoom::clean() {
    BotLink::instance().onAudioOut(nullptr);
    BotLink::instance().onVideoOut(nullptr);
    {
        std::lock_guard lock(m_videoMutex);
        if (m_virtualVideo) m_virtualVideo->stop();
    }

    if (m_meetingService)
        DestroyMeetingService(m_meetingService);

    if (m_settingService)
        DestroySettingService(m_settingService);

    if (m_authService)
        DestroyAuthService(m_authService);

    if (m_audioHelper)
        m_audioHelper->unSubscribe();

    if (m_videoHelper)
        m_videoHelper->unSubscribe();

    ZoomSDKVirtualAudioMic* micToDelete = nullptr;
    {
        std::lock_guard lock(m_micMutex);
        micToDelete = m_virtualMic;
        m_virtualMic = nullptr;
    }
    delete micToDelete;
    ZoomSDKVirtualVideoSource* videoToDelete = nullptr;
    {
        std::lock_guard lock(m_videoMutex);
        videoToDelete = m_virtualVideo;
        m_virtualVideo = nullptr;
    }
    delete videoToDelete;
    delete m_renderDelegate;
    return CleanUPSDK();
}

SDKError Zoom::startRawRecording() {
    if (m_meetingService->GetMeetingStatus() != ZOOM_SDK_NAMESPACE::MEETING_STATUS_INMEETING) {
        Log::error("You must be in a meeting to start raw recording");
        return SDKERR_WRONG_USAGE;
    }

    auto recCtl = m_meetingService->GetMeetingRecordingController();
    if (!recCtl) {
        Log::error("Failed to get meeting recording controller");
        return SDKERR_INTERNAL_ERROR;
    }

    auto err = recCtl->StartRawRecording();
    if (hasError(err, "start raw recording"))
        return err;

    if (m_config.useRawVideo()) {
        if (!m_renderDelegate) {
            m_renderDelegate = new ZoomSDKRendererDelegate();
            m_videoSource = new ZoomSDKVideoSource();
        }

        err = createRenderer(&m_videoHelper, m_renderDelegate);
        if (hasError(err, "create raw video renderer"))
            return err;

        m_renderDelegate->setDir(m_config.videoDir());
        m_renderDelegate->setFilename(m_config.videoFile());
        
        auto participantCtl = m_meetingService->GetMeetingParticipantsController();
        auto uid = participantCtl->GetParticipantsList()->GetItem(0);

        m_videoHelper->setRawDataResolution(ZoomSDKResolution_720P);
        err = m_videoHelper->subscribe(uid, RAW_DATA_TYPE_VIDEO);
        if (hasError(err, "subscribe to raw video"))
            return err;

        Log::info("writing video raw data to " + m_renderDelegate->dir() + "/" + m_renderDelegate->filename());

  /*      auto* videoSourceHelper = GetRawdataVideoSourceHelper();
        if (!videoSourceHelper) {
            Log::error("Initializing Video Source Helper");
            return SDKERR_UNINITIALIZE;
        }

        err = videoSourceHelper->setExternalVideoSource(m_videoSource);
        if (hasError(err, "set video source"))
            return err;

        auto* videoSettings = m_settingService->GetVideoSettings();
        videoSettings->EnableAutoTurnOffVideoWhenJoinMeeting(false);

       auto* sender = m_videoSource->getSender();
        SDKError e;
        do {
            Log::info("attempting unmute");
            auto* videoCtl = m_meetingService->GetMeetingVideoController();
            e = videoCtl->UnmuteVideo();
            if (hasError(e, "unmute")) sleep(1);
        } while (hasError(e));*/

    }

    if (m_config.useRawAudio()) {
        auto* audioController = m_meetingService->GetMeetingAudioController();
        if (audioController) {
            auto voipErr = audioController->JoinVoip();
            if (hasError(voipErr, "join VoIP")) {
                Log::error("Failed to join VoIP audio");
            }
        }

        m_audioHelper = GetAudioRawdataHelper();
        if (!m_audioHelper)
            return SDKERR_UNINITIALIZE;

        if (!m_audioSource) {
            auto mixedAudio = !m_config.separateParticipantAudio();
            auto transcribe = m_config.transcribe();

            m_audioSource = new ZoomSDKAudioRawDataDelegate(mixedAudio, transcribe);
            m_audioSource->setDir(m_config.audioDir());
            m_audioSource->setFilename(m_config.audioFile());
        }

        err = m_audioHelper->subscribe(m_audioSource);
        if (hasError(err, "subscribe to raw audio"))
            return err;

        {
            std::lock_guard lock(m_micMutex);
            if (!m_virtualMic) {
                m_virtualMic = new ZoomSDKVirtualAudioMic();
            }
        }
        BotLink::instance().onAudioOut([this](const char* data, size_t len) {
            std::lock_guard lock(m_micMutex);
            if (m_virtualMic) m_virtualMic->push(data, len);
        });
        {
            std::lock_guard lock(m_videoMutex);
            if (!m_virtualVideo) {
                m_virtualVideo = new ZoomSDKVirtualVideoSource();
            }
        }
        BotLink::instance().onVideoOut([this](int w, int h, const char* data, size_t len) {
            std::lock_guard lock(m_videoMutex);
            if (m_virtualVideo) m_virtualVideo->pushFrame(w, h, data, len);
        });
        // Register the virtual mic lazily when unmuting, after JoinVoip() finishes connecting
        // (registering before VoIP is ready causes IZoomSDKAudioRawDataSender::send() -> 13).

        auto* participants = m_meetingService->GetMeetingParticipantsController();
        auto* chatController = m_meetingService->GetMeetingChatController();
        if (!participants || !audioController || !chatController)
            return SDKERR_UNINITIALIZE;

        err = audioController->SetEvent(new SpeakerEvents(participants));
        if (hasError(err, "listen for active speakers")) return err;
        err = participants->SetEvent(new ParticipantEvents(participants));
        if (hasError(err, "listen for participants")) return err;
        err = chatController->SetEvent(new ChatEvents(participants));
        if (hasError(err, "listen for chat")) return err;

        auto* info = m_meetingService->GetMeetingInfo();
        auto* myself = participants->GetMySelfUser();
        BotLink::instance().event({
            {"type", picojson::value(string("meeting"))},
            {"id", picojson::value(m_config.meetingId())},
            {"self_id", picojson::value(static_cast<double>(myself ? myself->GetUserID() : 0))},
            {"topic", picojson::value(string(info && info->GetMeetingTopic() ? info->GetMeetingTopic() : ""))}});
        sendParticipants(participants);
        BotLink::instance().event("joined");
    }

    return SDKERR_SUCCESS;
}

SDKError Zoom::stopRawRecording() {
    auto recCtrl = m_meetingService->GetMeetingRecordingController();
    auto err = recCtrl->StopRawRecording();
    hasError(err, "stop raw recording");

    return err;
}

void Zoom::connectSidecar() {
    if (!BotLink::instance().connect(m_config.socket())) {
        Log::error("cannot connect to the sidecar socket " + m_config.socket());
        exit(1);
    }
    BotLink::instance().onCommand([this](const picojson::object& command) {
        auto type = command.find("type");
        if (type == command.end() || !type->second.is<string>()) return;
        if (type->second.get<string>() == "leave") {
            // atexit leaves the meeting and cleans up the SDK.
            BotLink::instance().event("left");
            exit(0);
        }
        auto text = command.find("text");
        if (type->second.get<string>() == "send_chat" && text != command.end() &&
            text->second.is<string>())
            sendChat(text->second.get<string>());
        if (type->second.get<string>() == "mic_mute") {
            auto muted = command.find("muted");
            bool value = muted == command.end() || !muted->second.is<bool>() || muted->second.get<bool>();
            if (value) {
                std::lock_guard lock(m_micMutex);
                if (m_virtualMic) m_virtualMic->clear();
            }
            auto* flag = new bool(value);
            g_idle_add([](gpointer data) -> gboolean {
                bool mutedFlag = *static_cast<bool*>(data);
                delete static_cast<bool*>(data);
                Zoom::getInstance().setMicMuted(mutedFlag);
                return G_SOURCE_REMOVE;
            }, flag);
        }
        if (type->second.get<string>() == "mic_clear") {
            std::lock_guard lock(m_micMutex);
            if (m_virtualMic) m_virtualMic->clear();
        }
        if (type->second.get<string>() == "video_mute") {
            auto muted = command.find("muted");
            bool value = muted == command.end() || !muted->second.is<bool>() || muted->second.get<bool>();
            if (value) {
                std::lock_guard lock(m_videoMutex);
                if (m_virtualVideo) m_virtualVideo->clear();
            }
            auto* flag = new bool(value);
            g_idle_add([](gpointer data) -> gboolean {
                bool mutedFlag = *static_cast<bool*>(data);
                delete static_cast<bool*>(data);
                Zoom::getInstance().setVideoMuted(mutedFlag);
                return G_SOURCE_REMOVE;
            }, flag);
        }
    });
}

SDKError Zoom::setMicMuted(bool muted) {
    m_wantUnmuted = !muted;
    if (!m_meetingService) return SDKERR_UNINITIALIZE;
    auto* audio = m_meetingService->GetMeetingAudioController();
    if (!audio) return SDKERR_UNINITIALIZE;
    unsigned int selfId = 0;
    AudioType audioType = AUDIOTYPE_NONE;
    if (auto* participants = m_meetingService->GetMeetingParticipantsController()) {
        if (auto* myself = participants->GetMySelfUser()) {
            selfId = myself->GetUserID();
            audioType = myself->GetAudioJoinType();
        }
    }
    if (!muted) {
        if (audioType != AUDIOTYPE_VOIP) {
            Log::info("waiting for VoIP before enabling virtual mic (audioType=" +
                      std::to_string(audioType) + ")");
            g_timeout_add(250, [](gpointer) -> gboolean {
                auto& z = Zoom::getInstance();
                if (!z.m_wantUnmuted) return G_SOURCE_REMOVE;
                z.setMicMuted(false);
                return G_SOURCE_REMOVE;
            }, nullptr);
            return SDKERR_SUCCESS;
        }
        if (!m_externalAudioRegistered && m_audioHelper && m_virtualMic) {
            auto micErr = m_audioHelper->setExternalAudioSource(m_virtualMic);
            if (!hasError(micErr, "set external audio source")) {
                m_externalAudioRegistered = true;
            }
        }
    }
    auto err = muted ? audio->MuteAudio(selfId, true) : audio->UnMuteAudio(selfId);
    hasError(err, muted ? "mute virtual mic" : "unmute virtual mic");
    return err;
}

SDKError Zoom::setVideoMuted(bool muted) {
    if (!m_meetingService) return SDKERR_UNINITIALIZE;
    auto* videoCtl = m_meetingService->GetMeetingVideoController();
    if (!videoCtl) return SDKERR_UNINITIALIZE;
    if (!muted) {
        if (m_settingService) {
            if (auto* videoSettings = m_settingService->GetVideoSettings()) {
                videoSettings->EnableAutoTurnOffVideoWhenJoinMeeting(false);
            }
        }
        if (!m_externalVideoRegistered && m_virtualVideo) {
            auto* videoSourceHelper = GetRawdataVideoSourceHelper();
            if (!videoSourceHelper) {
                Log::error("GetRawdataVideoSourceHelper returned null");
                return SDKERR_UNINITIALIZE;
            }
            auto regErr = videoSourceHelper->setExternalVideoSource(
                m_virtualVideo, FrameDataFormat_I420_FULL);
            if (!hasError(regErr, "set external video source")) {
                m_externalVideoRegistered = true;
            }
        }
    }
    auto err = muted ? videoCtl->MuteVideo() : videoCtl->UnmuteVideo();
    hasError(err, muted ? "mute virtual camera" : "unmute virtual camera");
    return err;
}

SDKError Zoom::sendChat(const string& text) {
    auto* chat = m_meetingService->GetMeetingChatController();
    if (!chat) return SDKERR_UNINITIALIZE;
    auto* builder = chat->GetChatMessageBuilder();
    if (!builder) return SDKERR_UNINITIALIZE;
    builder->SetContent(text.c_str())->SetReceiver(0)->SetMessageType(SDKChatMessageType_To_All);
    auto err = chat->SendChatMsgTo(builder->Build());
    hasError(err, "send chat message");
    return err;
}

bool Zoom::isMeetingStart() {
    return m_config.isMeetingStart();
}


bool Zoom::hasError(const SDKError e, const string& action) {
    auto isError = e != SDKERR_SUCCESS;

    if(!action.empty()) {
        if (isError) {
            stringstream ss;
            ss << "failed to " << action << " with status " << e;
            Log::error(ss.str());
        } else {
            Log::success(action);
        }
    }
    return isError;
}
