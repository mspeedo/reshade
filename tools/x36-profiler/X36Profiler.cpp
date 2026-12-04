#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <imgui.h>
#include <reshade.hpp>
#include "ProfileBridge.hpp"
#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cwchar>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <limits>
#include <locale>
#include <map>
#include <string>
#include <vector>

extern "C" __declspec(dllexport) const char *NAME = "X36 Live GPU Profiler";
extern "C" __declspec(dllexport) const char *DESCRIPTION = "Raw named pass and whole-technique GPU timestamps for EOTF Boost.";

namespace {
using namespace reshade::api;
namespace fs = std::filesystem;
using Clock = std::chrono::steady_clock;
struct Setting { const char *name; char kind; };
constexpr Setting settings[] = {
    {"EnableEOTFBoost",'b'}, {"EnableHighlightDetailRecovery",'b'}, {"EnableNeuralSharpen",'b'},
    {"NeuralSharpenIntensity",'f'}, {"NeuralSharpenMotionBoost",'f'}, {"HDRSaturationPercent",'i'},
    {"EnableColorPreservingBoostMode",'b'}, {"APLMeasurementRate",'i'}, {"APLInputMode",'i'},
    {"BoostRollOff",'f'}, {"BoostRollOffShape",'f'}, {"MaxAPLBoostStrength",'f'},
    {"CompensationFreezeAPLPercent",'f'}, {"TransitionSpeed",'f'}, {"TransitionFallScale",'f'},
    {"APLReferenceWhiteNits",'f'}, {"SIGNAL_REFERENCE_NITS",'f'}, {"EnablePQHDRLUT",'b'}, {"ShowOSD",'b'},
    {"ShowAPLGraph",'b'}
};
constexpr size_t SettingCount=sizeof(settings)/sizeof(settings[0]);
constexpr size_t MaxFrames=100000;
struct Row {
    uint64_t frame=0, readFrame=0, heap=0, freq=0;
    uint32_t slot=0, count=0, w=0,h=0, marker=0;
    bool overlayOpen=false;
    int64_t unixUs=0;
    double elapsed=0, presentInterval=0;
    std::array<double,SettingCount> values{};
    std::vector<uint64_t> ticks;
    std::string status="pending";
};
struct __declspec(uuid("D43E8559-66EC-4584-B0D0-AD8F8BC2B258")) State {
    bool recording=false, draining=false, overlay=false;
    int seconds=20, drainFrames=0;
    uint32_t marker=0;
    uint64_t missingTechniqueFrames=0;
    bool submittedSincePresent=false;
    Clock::time_point start{}, lastPresent{};
    double presentInterval=0;
    effect_technique target={};
    std::string effectName;
    std::array<effect_uniform_variable,SettingCount> handles{};
    std::vector<std::string> passNames;
    std::vector<Row> rows;
    std::map<std::pair<uint64_t,uint32_t>,size_t> pending;
    std::string status="F9: start/stop capture; F8: mark event";
    fs::path output;
    bool bridgeAvailable=false;
};
X36ProfileRegister registerBridge=nullptr;
static double ms(Clock::duration d) {return std::chrono::duration<double,std::milli>(d).count();}
static double diff(uint64_t a,uint64_t b,uint64_t hz) {
    if(!hz)return std::numeric_limits<double>::quiet_NaN();
    return a>=b?double(a-b)*1000.0/double(hz):-double(b-a)*1000.0/double(hz);
}
static void field(std::ostream& out,double v) {if(std::isfinite(v))out<<v;}
static void csv(std::ostream& out,const std::string& str) {
    out<<'"';for(char c:str){if(c=='"')out<<'"';out<<c;}out<<'"';
}
static fs::path directory() {
    wchar_t root[32768]={};
    DWORD n=GetEnvironmentVariableW(L"LOCALAPPDATA",root,DWORD(sizeof(root)/sizeof(root[0])));
    fs::path dir=n&&n<sizeof(root)/sizeof(root[0])?fs::path(root):fs::temp_directory_path();
    SYSTEMTIME t;GetLocalTime(&t);
    wchar_t name[128]={};
    swprintf_s(name,L"%04u%02u%02u_%02u%02u%02u_%03u_%lu",
        unsigned(t.wYear),unsigned(t.wMonth),unsigned(t.wDay),unsigned(t.wHour),unsigned(t.wMinute),unsigned(t.wSecond),
        unsigned(t.wMilliseconds),GetCurrentProcessId());
    dir/=L"X36Profiler";dir/=name;fs::create_directories(dir);return dir;
}
static void save(effect_runtime* rt,State& s,const char* why) {
    s.recording=false;s.draining=false;
    for(const auto& item:s.pending)s.rows[item.second].status="drain_incomplete";
    s.pending.clear();
    if(s.rows.empty()) {s.status="No X36 timestamps captured. Enable the technique and use the matching instrumented ReShade DLL.";return;}
    s.output=directory();
    std::ofstream frames(s.output/"frames.csv"),passes(s.output/"passes.csv"),meta(s.output/"session.txt");
    frames.imbue(std::locale::classic());passes.imbue(std::locale::classic());meta.imbue(std::locale::classic());
    frames<<std::fixed<<std::setprecision(9);passes<<std::fixed<<std::setprecision(9);
    frames<<"frame,read_frame,elapsed_ms,unix_us,previous_present_interval_ms,width,height,marker,overlay_open,status,timestamp_hz,technique_ms,sum_pass_ms,outside_pass_ms";
    for(const auto& v:settings)frames<<','<<v.name;
    frames<<'\n';
    passes<<"frame,pass_index,pass_name,start_ticks,end_ticks,start_relative_ms,end_relative_ms,pass_ms,gap_before_ms\n";
    size_t valid=0;
    for(const auto& row:s.rows) {
        const bool ok=row.status=="ok"&&row.ticks.size()==2ull+2ull*row.count;
        double total=0,sum=0;
        if(ok) {
            ++valid;total=diff(row.ticks[1],row.ticks[0],row.freq);
            uint64_t previous=row.ticks[0];
            for(uint32_t p=0;p<row.count;++p) {
                uint64_t a=row.ticks[2+p*2],b=row.ticks[3+p*2];const double dur=diff(b,a,row.freq);
                sum+=dur;
                passes<<row.frame<<','<<p<<',';csv(passes,s.passNames[p]);
                passes<<','<<a<<','<<b<<','<<diff(a,row.ticks[0],row.freq)<<','<<diff(b,row.ticks[0],row.freq)
                      <<','<<dur<<','<<diff(a,previous,row.freq)<<'\n';
                previous=b;
            }
        }
        frames<<row.frame<<',';if(row.readFrame)frames<<row.readFrame;
        frames<<','<<row.elapsed<<','<<row.unixUs<<',';field(frames,row.presentInterval);
        frames<<','<<row.w<<','<<row.h<<','<<row.marker<<','<<int(row.overlayOpen)<<','<<row.status<<','<<row.freq<<',';
        if(ok)frames<<total<<','<<sum<<','<<total-sum;
        else frames<<",,";
        for(double v:row.values){frames<<',';field(frames,v);}
        frames<<'\n';
    }
    meta<<"Profiler schema: 1\nEffect: "<<s.effectName<<"\nTechnique: EOTF_Boost_1D_APL_LUT\n"
        <<"API: "<<(rt->get_device()->get_api()==device_api::d3d12?"DX12":rt->get_device()->get_api()==device_api::d3d11?"DX11":"other")
        <<"\nStop reason: "<<why<<"\nSubmitted: "<<s.rows.size()<<"\nValid: "<<valid
        <<"\nUnavailable: "<<s.rows.size()-valid<<"\nPresent callbacks without target submission: "<<s.missingTechniqueFrames
        <<"\nTiming: existing ReShade GPU timestamp pairs; includes barriers, scheduling, and pass setup; not isolated shader instruction time.\n"
        <<"D3D11: existing runtime frequency, no independent per-frame disjoint validation.\n"
        <<"CPU intervals: previous runtime present callback interval, not GPU render time. Unix time is CPU submission time.\n"
        <<"A blank setting means unavailable; no GPU texture readback or shader modifications.\n";
    for(size_t p=0;p<s.passNames.size();++p)meta<<"Pass "<<p<<": "<<s.passNames[p]<<'\n';
    frames.flush();passes.flush();meta.flush();
    const bool success=bool(frames)&&bool(passes)&&bool(meta);
    s.status=success?"Saved "+std::to_string(valid)+"/"+std::to_string(s.rows.size())+" valid frames.":"Failed to write profiler logs.";
    reshade::log::message(success?reshade::log::level::info:reshade::log::level::error,s.status.c_str());
    s.rows.clear();s.passNames.clear();s.target={};s.handles={};
}
static void stop(State& s) {
    if(s.recording){s.recording=false;s.draining=true;s.drainFrames=0;s.status="Finishing pending GPU queries...";}
}
static void start(State& s) {
    s.rows.clear();s.rows.reserve(8192);s.passNames.clear();s.pending.clear();s.target={};s.handles={};
    s.effectName.clear();s.output.clear();s.marker=0;s.missingTechniqueFrames=0;s.submittedSincePresent=false;
    s.recording=true;s.draining=false;s.drainFrames=0;s.start=Clock::now();s.status="Recording X36 GPU timestamps...";
}
static double settingValue(effect_runtime* rt,effect_uniform_variable h,char type) {
    if(!h.handle)return std::numeric_limits<double>::quiet_NaN();
    if(type=='b'){bool v=false;rt->get_uniform_value_bool(h,&v,1);return v?1:0;}
    if(type=='i'){int32_t v=0;rt->get_uniform_value_int(h,&v,1);return v;}
    float v=0;rt->get_uniform_value_float(h,&v,1);return v;
}
static bool callback(effect_runtime* rt,effect_technique tech,uint32_t phase,uint64_t frame,uint64_t heap,
                     uint32_t slot,uint64_t hz,uint32_t count,const uint64_t* ticks,const char*const* names) {
    auto* s=rt->get_private_data<State>();
    if(!s||(!s->recording&&!s->draining))return false;
    try {
        if(phase==0) {
            if(!heap||!hz||count==0||count>64)return false;
            if(!s->target.handle) {
                // Capture one technique only. Filename need not be the canonical X36 name.
                char effect[1024]={};size_t len=sizeof(effect);
                rt->get_technique_effect_name(tech,effect,&len);
                s->effectName=effect;s->target=tech;
                for(size_t i=0;i<SettingCount;++i)
                    s->handles[i]=rt->find_uniform_variable(effect,settings[i].name);
            }
            return s->target.handle==tech.handle;
        }
        if(s->target.handle!=tech.handle)return false;
        const auto key=std::make_pair(heap,slot);
        if(phase==1) {
            auto it=s->pending.find(key);
            if(it==s->pending.end())return true; // Pre-recording or already drained slot.
            auto& row=s->rows[it->second];row.readFrame=frame;
            if(!ticks)row.status="query_not_ready";
            else if(frame<=row.frame||row.freq!=hz||row.count!=count)row.status="query_identity_mismatch";
            else {
                bool valid=ticks[0]!=0&&ticks[1]>=ticks[0];
                for(uint32_t i=0;i<count;++i)
                    valid=valid&&ticks[2+i*2]>=ticks[0]&&ticks[3+i*2]>=ticks[2+i*2]&&ticks[3+i*2]<=ticks[1];
                if(valid){row.ticks.assign(ticks,ticks+2+2*count);row.status="ok";}
                else row.status="invalid_timestamps";
            }
            s->pending.erase(it);return true;
        }
        if(phase==2&&s->recording) {
            if(s->rows.size()>=MaxFrames){stop(*s);return true;}
            if(s->passNames.empty()) {
                for(uint32_t i=0;i<count;++i)s->passNames.emplace_back(names[i]&&*names[i]?names[i]:"unnamed");
            } else {
                bool same=count==s->passNames.size();
                if(same)for(uint32_t i=0;i<count;++i)same=same&&s->passNames[i]==(names[i]&&*names[i]?names[i]:"unnamed");
                if(!same){stop(*s);return true;}
            }
            if(s->submittedSincePresent) {
                // Query slot is reused in the same frame; cannot identify distinct invocations reliably.
                if(auto it=s->pending.find(key);it!=s->pending.end()){
                    s->rows[it->second].status="duplicate_technique";s->pending.erase(it);
                }
                stop(*s);return true;
            }
            s->submittedSincePresent=true;
            Row row;row.frame=frame;row.heap=heap;row.slot=slot;row.freq=hz;row.count=count;row.marker=s->marker;
            row.elapsed=ms(Clock::now()-s->start);row.presentInterval=s->presentInterval;row.overlayOpen=s->overlay;
            row.unixUs=std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::system_clock::now().time_since_epoch()).count();
            rt->get_screenshot_width_and_height(&row.w,&row.h);
            for(size_t i=0;i<SettingCount;++i)row.values[i]=settingValue(rt,s->handles[i],settings[i].kind);
            s->pending[key]=s->rows.size();s->rows.push_back(std::move(row));return true;
        }
        return true;
    } catch(...) {
        s->recording=false;s->draining=true;s->drainFrames=16;
        return false;
    }
}
static void init(effect_runtime* rt) {
    auto& s=*rt->create_private_data<State>();s.bridgeAvailable=registerBridge!=nullptr;
    reshade::get_config_value(rt,"X36Profiler","DurationSeconds",s.seconds);
    s.seconds=std::clamp(s.seconds,0,120);
    if(!s.bridgeAvailable)s.status="Missing X36 timestamp bridge: install the matching profiler ReShade DLL.";
}
static void destroy(effect_runtime* rt) {
    auto* s=rt->get_private_data<State>();if(!s)return;
    try {if(s->recording||s->draining)save(rt,*s,"runtime destroyed");}catch(...){}
    rt->destroy_private_data<State>();
}
static void reload(effect_runtime* rt) {
    auto* s=rt->get_private_data<State>();if(!s)return;
    try {if(s->recording||s->draining)save(rt,*s,"effect reloaded");}catch(...){s->recording=s->draining=false;}
    s->target={};s->handles={};
}
static bool overlay(effect_runtime* rt,bool open,input_source) {
    if(auto* s=rt->get_private_data<State>())s->overlay=open;
    return false;
}
static void present(effect_runtime* rt) {
    auto* s=rt->get_private_data<State>();if(!s||!s->bridgeAvailable)return;
    try {
        auto now=Clock::now();
        if(s->lastPresent.time_since_epoch().count())s->presentInterval=ms(now-s->lastPresent);
        s->lastPresent=now;
        if(s->recording&&!s->submittedSincePresent)++s->missingTechniqueFrames;
        s->submittedSincePresent=false;
        if(!s->overlay&&rt->is_key_pressed(VK_F9)) {
            if(s->recording)stop(*s);
            else if(!s->draining)start(*s);
        }
        if(s->recording&&!s->overlay&&rt->is_key_pressed(VK_F8))++s->marker;
        if(s->recording&&s->seconds>0&&ms(now-s->start)>=s->seconds*1000.0)stop(*s);
        if(s->draining&&(s->pending.empty()||++s->drainFrames>=16))save(rt,*s,"capture ended");
    } catch(...) {s->recording=s->draining=false;s->status="Profiler error; capture stopped.";}
}
static void drawSettings(effect_runtime* rt) {
    auto* s=rt->get_private_data<State>();if(!s)return;
    ImGui::TextUnformatted("F9: start/stop | F8: mark an event in the CSV");
    ImGui::TextUnformatted("The existing ReShade GPU timestamp queries are recorded without extra GPU passes.");
    if(!s->recording&&!s->draining) {
        if(ImGui::SliderInt("Duration (0 = manual)",&s->seconds,0,120))
            reshade::set_config_value(rt,"X36Profiler","DurationSeconds",s->seconds);
        if(s->bridgeAvailable&&ImGui::Button("Start capture"))start(*s);
    } else if(s->recording) {
        ImGui::Text("Recorded %zu frames",s->rows.size());
        if(ImGui::Button("Stop capture"))stop(*s);
        ImGui::SameLine();if(ImGui::Button("Mark"))++s->marker;
    }
    ImGui::TextWrapped("%s",s->status.c_str());
    if(!s->output.empty())ImGui::TextWrapped("%s",s->output.u8string().c_str());
}
}
BOOL APIENTRY DllMain(HMODULE mod,DWORD reason,LPVOID) {
    if(reason==DLL_PROCESS_ATTACH) {
        if(!reshade::register_addon(mod))return FALSE;
        auto module=reshade::internal::get_reshade_module_handle();
        registerBridge=reinterpret_cast<X36ProfileRegister>(GetProcAddress(module,"X36ProfilerSetCallback"));
        if(registerBridge)registerBridge(callback);
        reshade::register_event<reshade::addon_event::init_effect_runtime>(init);
        reshade::register_event<reshade::addon_event::destroy_effect_runtime>(destroy);
        reshade::register_event<reshade::addon_event::reshade_reloaded_effects>(reload);
        reshade::register_event<reshade::addon_event::reshade_present>(present);
        reshade::register_event<reshade::addon_event::reshade_open_overlay>(overlay);
        reshade::register_overlay(nullptr,drawSettings);
    } else if(reason==DLL_PROCESS_DETACH) {
        if(registerBridge)registerBridge(nullptr);
        reshade::unregister_addon(mod);
    }
    return TRUE;
}
