#include "ZoomSDKAudioRawDataDelegate.h"
#include "../BotLink.h"


ZoomSDKAudioRawDataDelegate::ZoomSDKAudioRawDataDelegate(bool useMixedAudio = true, bool transcribe = false) : m_useMixedAudio(useMixedAudio), m_transcribe(transcribe){}

void ZoomSDKAudioRawDataDelegate::onMixedAudioRawDataReceived(AudioRawData *data) {
    if (!m_useMixedAudio) return;

    // write to socket
    if (m_transcribe) {
        server.writeBuf(data->GetBuffer(), data->GetBufferLen());
        return;
    }

    // or write to file
    if (m_dir.empty())
        return Log::error("Output Directory cannot be blank");


    if (m_filename.empty())
        m_filename = "test.pcm";


    stringstream path;
    path << m_dir << "/" << m_filename;

    writeToFile(path.str(), data);
}



void ZoomSDKAudioRawDataDelegate::onOneWayAudioRawDataReceived(AudioRawData* data, uint32_t node_id) {
    if (data->GetSampleRate() != 32000 || data->GetChannelNum() != 1) {
        static bool logged = false;
        if (!logged) Log::error("sidecar link requires PCM16 32000Hz mono, got " +
                                std::to_string(data->GetSampleRate()) + "Hz x" +
                                std::to_string(data->GetChannelNum()));
        logged = true;
        return;
    }
    BotLink::instance().audio(node_id, data->GetBuffer(), data->GetBufferLen());
}

void ZoomSDKAudioRawDataDelegate::onShareAudioRawDataReceived(AudioRawData* data, unsigned int user_id) {
    stringstream ss;
    ss << "Shared Audio Raw data: " << data->GetBufferLen() / 10 << "k at " << data->GetSampleRate() << "Hz";
    Log::info(ss.str());
}


void ZoomSDKAudioRawDataDelegate::writeToFile(const string &path, AudioRawData *data)
{
    static std::ofstream file;
	file.open(path, std::ios::out | std::ios::binary | std::ios::app);

	if (!file.is_open())
        return Log::error("failed to open audio file path: " + path);
	
    file.write(data->GetBuffer(), data->GetBufferLen());

    file.close();
	file.flush();

    stringstream ss;
    ss << "Writing " << data->GetBufferLen() << "b to " << path << " at " << data->GetSampleRate() << "Hz";

    //Log::info(ss.str());
}

string ZoomSDKAudioRawDataDelegate::dir() const 
{
    return m_dir;
}
void ZoomSDKAudioRawDataDelegate::setDir(const string &dir)
{
    m_dir = dir;
}

string ZoomSDKAudioRawDataDelegate::filename() const 
{
    return m_filename;
}
void ZoomSDKAudioRawDataDelegate::setFilename(const string &filename)
{
    m_filename = filename;
}
