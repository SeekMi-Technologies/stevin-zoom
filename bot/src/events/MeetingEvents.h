#pragma once

// Speaker, participant and chat events forwarded to the sidecar.

#include <cstdlib>
#include <functional>
#include <string>

#include "meeting_service_components/meeting_audio_interface.h"
#include "meeting_service_components/meeting_chat_interface.h"
#include "meeting_service_components/meeting_participants_ctrl_interface.h"
#include "meeting_service_components/meeting_sharing_interface.h"
#include "meeting_service_components/meeting_video_interface.h"

#include "../BotLink.h"

inline unsigned int selfId(ZOOMSDK::IMeetingParticipantsController* participants) {
    auto* self = participants->GetMySelfUser();
    return self ? self->GetUserID() : 0;
}

inline void sendParticipants(ZOOMSDK::IMeetingParticipantsController* participants) {
    picojson::array rows;
    auto self = selfId(participants);
    auto* ids = participants->GetParticipantsList();
    if (ids) for (int i = 0; i < ids->GetCount(); ++i) {
        auto id = ids->GetItem(i);
        if (id == self) continue;
        auto* user = participants->GetUserByUserID(id);
        if (!user || !user->GetUserName()) continue;
        rows.emplace_back(picojson::object{
            {"id", picojson::value(static_cast<double>(id))},
            {"name", picojson::value(std::string(user->GetUserName()))}});
    }
    BotLink::instance().event({
        {"type", picojson::value(std::string("participants"))},
        {"participants", picojson::value(rows)}});
}

class SpeakerEvents : public ZOOMSDK::IMeetingAudioCtrlEvent {
    ZOOMSDK::IMeetingParticipantsController* m_participants;
public:
    explicit SpeakerEvents(ZOOMSDK::IMeetingParticipantsController* value) : m_participants(value) {}

    void onUserActiveAudioChange(ZOOMSDK::IList<unsigned int>* ids) override {
        picojson::array speakers;
        auto self = selfId(m_participants);
        if (ids) for (int i = 0; i < ids->GetCount(); ++i) {
            auto id = ids->GetItem(i);
            if (id != self) speakers.emplace_back(static_cast<double>(id));
        }
        BotLink::instance().event({
            {"type", picojson::value(std::string("active_speakers"))},
            {"ids", picojson::value(speakers)}});
    }

    void onUserAudioStatusChange(ZOOMSDK::IList<ZOOMSDK::IUserAudioStatus*>*, const zchar_t*) override {}
    void onHostRequestStartAudio(ZOOMSDK::IRequestStartAudioHandler*) override {}
    void onJoin3rdPartyTelephonyAudio(const zchar_t*) override {}
    void onMuteOnEntryStatusChange(bool) override {}
};

class ParticipantEvents : public ZOOMSDK::IMeetingParticipantsCtrlEvent {
    ZOOMSDK::IMeetingParticipantsController* m_participants;
    std::function<void()> m_onChanged;
public:
    explicit ParticipantEvents(
        ZOOMSDK::IMeetingParticipantsController* value,
        std::function<void()> onChanged = nullptr)
        : m_participants(value), m_onChanged(std::move(onChanged)) {}

    void onUserJoin(ZOOMSDK::IList<unsigned int>*, const zchar_t*) override {
        sendParticipants(m_participants);
        if (m_onChanged) m_onChanged();
    }
    void onUserLeft(ZOOMSDK::IList<unsigned int>*, const zchar_t*) override {
        sendParticipants(m_participants);
        if (m_onChanged) m_onChanged();
        // Nobody left to record: leave so the meeting can end and the notes go out.
        auto* ids = m_participants->GetParticipantsList();
        if (ids && ids->GetCount() <= 1) {
            BotLink::instance().event("left");
            exit(0);
        }
    }
    void onUserNamesChanged(ZOOMSDK::IList<unsigned int>*) override { sendParticipants(m_participants); }

    void onHostChangeNotification(unsigned int) override {}
    void onLowOrRaiseHandStatusChanged(bool, unsigned int) override {}
    void onCoHostChangeNotification(unsigned int, bool) override {}
    void onInvalidReclaimHostkey() override {}
    void onAllHandsLowered() override {}
    void onLocalRecordingStatusChanged(unsigned int, ZOOMSDK::RecordingStatus) override {}
    void onAllowParticipantsRenameNotification(bool) override {}
    void onAllowParticipantsUnmuteSelfNotification(bool) override {}
    void onAllowParticipantsStartVideoNotification(bool) override {}
    void onAllowParticipantsShareWhiteBoardNotification(bool) override {}
    void onRequestLocalRecordingPrivilegeChanged(ZOOMSDK::LocalRecordingRequestPrivilegeStatus) override {}
    void onAllowParticipantsRequestCloudRecording(bool) override {}
    void onInMeetingUserAvatarPathUpdated(unsigned int) override {}
    void onParticipantProfilePictureStatusChange(bool) override {}
    void onFocusModeStateChanged(bool) override {}
    void onFocusModeShareTypeChanged(ZOOMSDK::FocusModeShareType) override {}
    void onBotAuthorizerRelationChanged(unsigned int) override {}
    void onVirtualNameTagStatusChanged(bool, unsigned int) override {}
    void onVirtualNameTagRosterInfoUpdated(unsigned int) override {}
    void onGrantCoOwnerPrivilegeChanged(bool) override {}
};

class ChatEvents : public ZOOMSDK::IMeetingChatCtrlEvent {
    ZOOMSDK::IMeetingParticipantsController* m_participants;
public:
    explicit ChatEvents(ZOOMSDK::IMeetingParticipantsController* value) : m_participants(value) {}

    void onChatMsgNotification(ZOOMSDK::IChatMsgInfo* message, const zchar_t*) override {
        // Only messages everyone can see belong in the shared record.
        if (!message || !message->IsChatToAll() || !message->GetContent()) return;
        auto own = message->GetSenderUserId() == selfId(m_participants);
        auto* name = message->GetSenderDisplayName();
        BotLink::instance().event({
            {"type", picojson::value(std::string("chat"))},
            {"sender", picojson::value(std::string(name ? name : "Unknown participant"))},
            {"from_bot", picojson::value(own)},
            {"text", picojson::value(std::string(message->GetContent()))}});
    }

    void onChatStatusChangedNotification(ZOOMSDK::ChatStatus*) override {}
    void onChatMsgDeleteNotification(const zchar_t*, ZOOMSDK::SDKChatMessageDeleteType) override {}
    void onChatMessageEditNotification(ZOOMSDK::IChatMsgInfo*) override {}
    void onShareMeetingChatStatusChanged(bool) override {}
    void onFileSendStart(ZOOMSDK::ISDKFileSender*) override {}
    void onFileReceived(ZOOMSDK::ISDKFileReceiver*) override {}
    void onFileTransferProgress(ZOOMSDK::SDKFileTransferInfo*) override {}
};

class VideoEvents : public ZOOMSDK::IMeetingVideoCtrlEvent {
    std::function<void(unsigned int, ZOOMSDK::VideoStatus)> m_onStatus;
public:
    explicit VideoEvents(std::function<void(unsigned int, ZOOMSDK::VideoStatus)> onStatus)
        : m_onStatus(std::move(onStatus)) {}

    void onUserVideoStatusChange(unsigned int userId, ZOOMSDK::VideoStatus status) override {
        if (m_onStatus) m_onStatus(userId, status);
    }

    void onSpotlightedUserListChangeNotification(ZOOMSDK::IList<unsigned int>*) override {}
    void onHostRequestStartVideo(ZOOMSDK::IRequestStartVideoHandler*) override {}
    void onActiveSpeakerVideoUserChanged(unsigned int) override {}
    void onActiveVideoUserChanged(unsigned int) override {}
    void onHostVideoOrderUpdated(ZOOMSDK::IList<unsigned int>*) override {}
    void onLocalVideoOrderUpdated(ZOOMSDK::IList<unsigned int>*) override {}
    void onFollowHostVideoOrderChanged(bool) override {}
    void onUserVideoQualityChanged(ZOOMSDK::VideoConnectionQuality, unsigned int) override {}
    void onVideoAlphaChannelStatusChanged(bool) override {}
    void onCameraControlRequestReceived(
        unsigned int,
        ZOOMSDK::CameraControlRequestType,
        ZOOMSDK::ICameraControlRequestHandler*) override {}
    void onCameraControlRequestResult(
        unsigned int, ZOOMSDK::CameraControlRequestResult) override {}
};

class ShareEvents : public ZOOMSDK::IMeetingShareCtrlEvent {
    std::function<void(ZOOMSDK::ZoomSDKSharingSourceInfo)> m_onStatus;
public:
    explicit ShareEvents(std::function<void(ZOOMSDK::ZoomSDKSharingSourceInfo)> onStatus)
        : m_onStatus(std::move(onStatus)) {}

    void onSharingStatus(ZOOMSDK::ZoomSDKSharingSourceInfo shareInfo) override {
        if (m_onStatus) m_onStatus(shareInfo);
    }

    void onFailedToStartShare() override {}
    void onLockShareStatus(bool) override {}
    void onShareContentNotification(ZOOMSDK::ZoomSDKSharingSourceInfo) override {}
    void onMultiShareSwitchToSingleShareNeedConfirm(
        ZOOMSDK::IShareSwitchMultiToSingleConfirmHandler*) override {}
    void onShareSettingTypeChangedNotification(ZOOMSDK::ShareSettingType) override {}
    void onSharedVideoEnded() override {}
    void onVideoFileSharePlayError(ZOOMSDK::ZoomSDKVideoFileSharePlayError) override {}
    void onOptimizingShareForVideoClipStatusChanged(
        ZOOMSDK::ZoomSDKSharingSourceInfo) override {}
};
