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
#include <cstring>
#include <cwchar>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <limits>
#include <locale>
#include <map>
#include <string>
#include <vector>
#include <atomic>
#include <sstream>
#include <cctype>
#include <tuple>

extern "C" __declspec(dllexport) const char *NAME = "X36 Live GPU Profiler";
extern "C" __declspec(dllexport) const char *DESCRIPTION = "Raw named pass and whole-technique GPU timestamps for EOTF Boost.";

namespace {
using namespace reshade::api;
namespace fs = std::filesystem;
using Clock = std::chrono::steady_clock;
struct Setting { const char *name; char kind; };
constexpr Setting settings[] = {
    {"EnableEOTFBoost",'b'}, {"EnableHighlightDetailRecovery",'i'}, {"EnableNeuralSharpen",'b'},
    {"NeuralSharpenIntensity",'f'}, {"NeuralSharpenMotionBoost",'f'}, {"HDRSaturationPercent",'i'},
    {"EnableColorPreservingBoostMode",'b'}, {"APLMeasurementRate",'i'}, {"APLInputMode",'i'},
    {"BoostRollOff",'f'}, {"BoostRollOffShape",'f'}, {"MaxAPLBoostStrength",'f'},
    {"CompensationFreezeAPLPercent",'f'}, {"TransitionSpeed",'f'}, {"TransitionFallScale",'f'},
    {"APLReferenceWhiteNits",'f'}, {"SIGNAL_REFERENCE_NITS",'f'}, {"EnablePQHDRLUT",'b'}, {"ShowOSD",'b'},
    {"ShowAPLGraph",'b'},
    {"EnablePerceptualColorBoost",'b'}, {"PerceptualColorBoostStrength",'f'},
    {"EnableFixedColorVolumeBoost",'b'}, {"ColorVolumePeakNits",'f'},
    {"ColorVolumeLuminanceRecoveryPercent",'i'}, {"EnableColorVolumeICtCp",'b'}
};
constexpr size_t SettingCount=sizeof(settings)/sizeof(settings[0]);
constexpr size_t MaxFrames=100000;
// Drain the deeper D3D12 timestamp ring even with bursty MFG presents.
// A finite callback budget still fails closed if a pending query never returns.
static int drainLimit(effect_runtime* rt) {return rt->get_device()->get_api()==device_api::d3d12?128:16;}
struct Row {
    uint64_t frame=0, readFrame=0, heap=0, freq=0;
    uint32_t hostEpoch=0;
    uint64_t hostFrame=0;
    uint32_t slot=0, count=0, w=0,h=0, marker=0;
    bool overlayOpen=false;
    int64_t unixUs=0;
    double elapsed=0, presentInterval=0;
    std::array<double,SettingCount> values{};
    std::vector<uint64_t> ticks;
    std::string status="pending";
};
struct PairUniform { format type=format::unknown; double value=0; };
using PairUniforms=std::map<std::string,PairUniform>;
using UniformKey=std::tuple<std::string,std::string,uint32_t>;
using TechniqueKey=std::pair<std::string,std::string>;
struct UniformValue {
    format type=format::unknown;
    uint32_t rows=0,cols=0,arrays=0;
    std::vector<double> values;
};
using UniformChanges=std::map<UniformKey,UniformValue>;
struct LocalControl {
    std::string session, retired;
    fs::path dir;
    uint64_t last=0,pending=0;
    std::string action;
    bool reloadSeen=false,renderSeen=false;
    bool benchmarkReload=false,wasEnabled=false,attemptedEnable=false,cleanRetry=false;
    int profileSeconds=0,originalSeconds=20,pairWarmupMs=2000;
    bool pairReset=false;
    std::string compilePreviousPreset;
    bool compileRecoveryPreset=false;
    std::string profileEffect,profileTechnique;
    uint64_t profileGeneration=0;
    UniformChanges profileUniforms;
    std::map<TechniqueKey,bool> profileTechniques;
    Clock::time_point poll{},deadline{},warmup{};
    UniformChanges original,jobOriginal;
    std::map<TechniqueKey,bool> originalTechniques;
    bool originalEffectsCaptured=false,originalEffectsState=true;
    bool scoped=false;
    UniformChanges sessionOriginal;
    std::map<TechniqueKey,bool> sessionTechniques;
    bool sessionEffectsCaptured=false,sessionEffectsState=true;
    UniformChanges scopeExpected;
    std::map<TechniqueKey,bool> scopeTechniques;
    bool scopeEffectsSet=false,scopeEffectsState=true;
    uint64_t scopeGeneration=0;
    bool pair=false,pairInvalid=false,pairPreparing=false;
    char variant='A';
    PairUniforms pairSettings,pairMatrixOriginal;
    uint64_t reloadGeneration=0,pairGeneration=0;
    bool measurementActive=false, measurementRaw=false;
    bool measurementIdleMode=false, measurementPrepared=false, measurementOriginalEffects=true;
    uint64_t measurementGeneration=0;
    PairUniforms measurementSettings;
};
struct __declspec(uuid("D43E8559-66EC-4584-B0D0-AD8F8BC2B258")) State {
    bool recording=false, draining=false, overlay=false, fpsOnly=false;
    bool baselineRendered=false;
    int seconds=20, drainFrames=0;
    uint32_t marker=0;
    uint64_t missingTechniqueFrames=0;
    uint32_t phaseEpoch=0;
    uint64_t phaseFirst=0,phaseEnd=0,phaseSubmission=0;
    bool phaseSeen=false;
    bool submittedSincePresent=false;
    Clock::time_point start{}, lastPresent{};
    double presentInterval=0;
    effect_technique target={};
    std::string effectName,techniqueName;
    std::array<effect_uniform_variable,SettingCount> handles{};
    std::vector<std::string> passNames;
    std::vector<Row> rows;
    std::map<std::pair<uint64_t,uint32_t>,size_t> pending;
    std::string status="F9: start/stop capture; F8: mark event";
    fs::path output;
    bool bridgeAvailable=false;
    LocalControl control;
};
X36ProfileRegister registerBridge=nullptr;
bool pairTimestampAvailable=false;
using BridgeConfigFn=int(*)(effect_runtime*,unsigned,const char*,const char*,unsigned*);
BridgeConfigFn bridgeConfig=nullptr;
using BridgeConfigValuesFn=int(*)(effect_runtime*,bool,const char*,const char*,const char*const*,size_t,char*,size_t*);
BridgeConfigValuesFn bridgeConfigValues=nullptr;
using BridgeCompilePresetFn=int(*)(effect_runtime*,unsigned,const char*,const char*const*,size_t,char*,size_t*);
BridgeCompilePresetFn bridgeCompilePreset=nullptr;
// A host submission index is available only in the matching benchmark.
// Never infer a host frame from wall-clock time or ReShade's counter.
static bool hostPhase(uint32_t& epoch,uint64_t& frame) {
    char value[80]={};
    DWORD n=GetEnvironmentVariableA("X36_BENCH_PHASE",value,sizeof(value));
    unsigned e=0;unsigned long long f=0;char extra=0;
    if(!n||n>=sizeof(value)||std::sscanf(value,"%u %llu %c",&e,&f,&extra)!=2||!e)return false;
    epoch=e;frame=f;return true;
}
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
    frames<<",host_epoch,host_frame\n";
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
        frames<<',';if(row.hostEpoch)frames<<row.hostEpoch;
        frames<<',';if(row.hostEpoch)frames<<row.hostFrame;
        frames<<'\n';
    }
    meta<<"Profiler schema: 1\nEffect: "<<s.effectName<<"\nTechnique: "<<
        (s.effectName=="FPS_ONLY"?"FPS_ONLY":s.techniqueName.c_str())<<"\n"
        <<"API: "<<(rt->get_device()->get_api()==device_api::d3d12?"DX12":rt->get_device()->get_api()==device_api::d3d11?"DX11":"other")
        <<"\nStop reason: "<<why<<"\nSubmitted: "<<s.rows.size()<<"\nValid: "<<valid
        <<"\nUnavailable: "<<s.rows.size()-valid<<"\nPresent callbacks without target submission: "<<s.missingTechniqueFrames
        <<"\nTiming: existing ReShade GPU timestamp pairs; includes barriers, scheduling, and pass setup; not isolated shader instruction time.\n"
        <<"D3D11: existing runtime frequency, no independent per-frame disjoint validation.\n"
        <<"CPU intervals: previous runtime present callback interval, not GPU render time. Unix time is CPU submission time.\n"
        <<"A blank setting means unavailable; no GPU texture readback or shader modifications.\n";
    if(s.phaseEpoch)meta<<"Host phase epoch: "<<s.phaseEpoch<<"\nHost frame interval: "<<s.phaseFirst<<" "<<s.phaseEnd<<" (end exclusive)\n";
    for(size_t p=0;p<s.passNames.size();++p)meta<<"Pass "<<p<<": "<<s.passNames[p]<<'\n';
    bool snapshotOk=true;
    if(!s.control.profileEffect.empty()){
        std::ofstream snapshot(s.output/"profile_uniforms.csv");
        snapshot.imbue(std::locale::classic());snapshot<<std::setprecision(17);
        snapshot<<"uniform,index,rows,columns,array_length,values\n";
        for(const auto& item:s.control.profileUniforms){
            csv(snapshot,std::get<1>(item.first));
            snapshot<<','<<std::get<2>(item.first)<<','<<item.second.rows<<','<<item.second.cols<<','<<item.second.arrays<<',';
            std::ostringstream values;values.imbue(std::locale::classic());values<<std::setprecision(17);
            for(size_t i=0;i<item.second.values.size();++i){if(i)values<<' ';values<<item.second.values[i];}
            csv(snapshot,values.str());snapshot<<'\n';
        }
        snapshot.close();snapshotOk=bool(snapshot);
    }
    frames.flush();passes.flush();meta.flush();
    const bool success=snapshotOk&&bool(frames)&&bool(passes)&&bool(meta);
    s.status=success?"Saved "+std::to_string(valid)+"/"+std::to_string(s.rows.size())+" valid frames.":"Failed to write profiler logs.";
    reshade::log::message(success?reshade::log::level::info:reshade::log::level::error,s.status.c_str());
    s.rows.clear();s.passNames.clear();s.target={};s.handles={};s.fpsOnly=false;
}
static void stop(State& s) {
    if(s.recording){s.recording=false;s.draining=true;s.drainFrames=0;s.status="Finishing pending GPU queries...";}
}
static void start(State& s) {
    s.rows.clear();s.rows.reserve(8192);s.passNames.clear();s.pending.clear();s.target={};s.handles={};
    s.effectName.clear();s.techniqueName.clear();s.output.clear();s.marker=0;s.missingTechniqueFrames=0;s.submittedSincePresent=false;s.fpsOnly=false;
    s.phaseEpoch=0;s.phaseFirst=s.phaseEnd=s.phaseSubmission=0;s.phaseSeen=false;
    s.recording=true;s.draining=false;s.drainFrames=0;s.start=Clock::now();s.status="Recording X36 GPU timestamps...";
}
static double settingValue(effect_runtime* rt,effect_uniform_variable h,char type) {
    if(!h.handle)return std::numeric_limits<double>::quiet_NaN();
    if(type=='b'){bool v=false;rt->get_uniform_value_bool(h,&v,1);return v?1:0;}
    if(type=='i'){int32_t v=0;rt->get_uniform_value_int(h,&v,1);return v;}
    float v=0;rt->get_uniform_value_float(h,&v,1);return v;
}
constexpr char TargetEffect[]="EOTF_Boost_X36.fx";
constexpr char TargetTechnique[]="EOTF_Boost_1D_APL_LUT";
constexpr char CandidateEffect[]="EOTF_Boost_X36_BridgeCandidate.fx";
constexpr char CandidateTechnique[]="EOTF_Boost_1D_APL_LUT_BridgeCandidate";
static const char* activeEffect(const LocalControl& c) {return c.variant=='B'?CandidateEffect:TargetEffect;}
static const char* activeTechnique(const LocalControl& c) {return c.variant=='B'?CandidateTechnique:TargetTechnique;}
static bool callback(effect_runtime* rt,effect_technique tech,uint32_t phase,uint64_t frame,uint64_t heap,
                     uint32_t slot,uint64_t hz,uint32_t count,const uint64_t* ticks,const char*const* names) {
    auto* s=rt->get_private_data<State>();
    if(!s||s->fpsOnly||(!s->recording&&!s->draining))return false;
    try {
        if(phase==0) {
            if(s->phaseEpoch&&s->recording){
                uint32_t epoch=0;uint64_t index=0;
                if(!hostPhase(epoch,index)||epoch!=s->phaseEpoch){
                    if(s->phaseSeen)stop(*s);
                    else return false;
                }else{
                    s->phaseSeen=true;
                    if(index>=s->phaseEnd)stop(*s);
                    else if(index<s->phaseFirst)return false;
                    else s->phaseSubmission=index;
                }
            }
            if(!heap||!hz||count==0||count>64)return false;
            if(!s->target.handle) {
                // Capture one technique only. Filename need not be the canonical X36 name.
                char effect[1024]={};size_t len=sizeof(effect);
                rt->get_technique_effect_name(tech,effect,&len);
                if(!s->control.session.empty()) {
                    const auto& c=s->control;
                    const char* e=c.profileEffect.empty()?activeEffect(c):c.profileEffect.c_str();
                    const char* t=c.profileTechnique.empty()?activeTechnique(c):c.profileTechnique.c_str();
                    if(std::string(effect)!=e||rt->find_technique(e,t).handle!=tech.handle)return false;
                } else {
                    // Preserve manual X36 capture behavior on a generic DLL.
                    // Other consumers can select any technique through the ABI.
                    if(rt->find_technique(effect,TargetTechnique).handle!=tech.handle)return false;
                }
                char technique[513]={};size_t tn=sizeof(technique);
                rt->get_technique_name(tech,technique,&tn);
                if(!technique[0]||tn>=sizeof(technique))return false;
                s->effectName=effect;s->techniqueName=technique;s->target=tech;
                // Keep legacy X36 columns only for the existing X36 path.
                if(s->control.profileEffect.empty())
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
            if(s->phaseEpoch){
                uint32_t epoch=0;uint64_t index=0;
                if(!hostPhase(epoch,index)||epoch!=s->phaseEpoch||index!=s->phaseSubmission||
                    index<s->phaseFirst||index>=s->phaseEnd){stop(*s);return true;}
            }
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
            if(s->phaseEpoch){row.hostEpoch=s->phaseEpoch;row.hostFrame=s->phaseSubmission;}
            row.elapsed=ms(Clock::now()-s->start);row.presentInterval=s->presentInterval;row.overlayOpen=s->overlay;
            row.unixUs=std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::system_clock::now().time_since_epoch()).count();
            rt->get_screenshot_width_and_height(&row.w,&row.h);
            for(size_t i=0;i<SettingCount;++i)row.values[i]=settingValue(rt,s->handles[i],settings[i].kind);
            s->pending[key]=s->rows.size();s->rows.push_back(std::move(row));return true;
        }
        return true;
    } catch(...) {
        s->recording=false;s->draining=true;s->drainFrames=drainLimit(rt);
        return false;
    }
}
// Optional, explicitly leased local IPC for a manually started profiling session.
// Runtime-discovered ReShade controls only: no arbitrary files or commands.
static std::atomic<effect_runtime*> localOwner{nullptr};

static fs::path ipcRoot() {
    wchar_t root[32768]={};
    DWORD n=GetEnvironmentVariableW(L"LOCALAPPDATA",root,DWORD(sizeof(root)/sizeof(root[0])));
    return n&&n<sizeof(root)/sizeof(root[0]) ? fs::path(root)/L"X36Bridge" : fs::path{};
}
static bool sessionId(const std::string& id) {
    return id.size()==32&&std::all_of(id.begin(),id.end(),[](char c){return (c>='0'&&c<='9')||(c>='a'&&c<='f');});
}
static uint64_t unixSeconds() {
    return uint64_t(std::chrono::duration_cast<std::chrono::seconds>(std::chrono::system_clock::now().time_since_epoch()).count());
}
static bool reply(const fs::path& path,const std::string& body) {
    fs::path tmp=path;tmp+=L".tmp";
    {std::ofstream f(tmp,std::ios::binary|std::ios::trunc);f<<body;if(!f)return false;}
    return MoveFileExW(tmp.c_str(),path.c_str(),MOVEFILE_REPLACE_EXISTING|MOVEFILE_WRITE_THROUGH)!=0;
}
static void respond(LocalControl& c,bool ok,const std::string& message) {
    if(c.pending)reply(c.dir/(std::to_string(c.pending)+".result"),std::string(ok?"ok\n":"error\n")+message+"\n");
    c.pending=0;c.action.clear();c.profileEffect.clear();c.profileTechnique.clear();c.profileUniforms.clear();c.profileTechniques.clear();
    // A completed capture may have left a slow polling deadline. Resume
    // transition polling immediately so the next resident switch is prompt.
    if(c.pair||c.pairPreparing)c.poll=Clock::now();
}
static size_t controlIndex(const std::string& name) {
    for(size_t i=0;i<SettingCount;++i)if(name==settings[i].name)return i;
    return SettingCount;
}
// User uniforms are validated against the loaded runtime type, not a shader-name or UI-range allowlist.
static const char* uniformKind(format type) {
    switch(type){
    case format::r32_typeless:return "bool";
    case format::r32_sint:return "int";
    case format::r32_uint:return "uint";
    case format::r32_float:return "float";
    case format::r16_sint:return "min16int";
    case format::r16_uint:return "min16uint";
    case format::r16_float:return "min16float";
    default:return nullptr;
    }
}
static bool uniformInfo(effect_runtime* rt,effect_uniform_variable h,UniformValue& v) {
    if(!h.handle)return false;
    char source[256]={};
    if(rt->get_annotation_string_from_uniform_variable(h,"source",source)&&source[0])return false;
    rt->get_uniform_variable_type(h,&v.type,&v.rows,&v.cols,&v.arrays);
    return uniformKind(v.type)&&v.rows>=1&&v.rows<=4&&v.cols>=1&&v.cols<=4;
}
static bool readUniform(effect_runtime* rt,const UniformKey& key,UniformValue& v) {
    auto h=rt->find_uniform_variable(std::get<0>(key).c_str(),std::get<1>(key).c_str());
    const uint32_t index=std::get<2>(key);
    if(!uniformInfo(rt,h,v)||index>=std::max(1u,v.arrays))return false;
    const size_t count=size_t(v.rows)*v.cols;
    v.values.resize(count);
    std::array<bool,16> bv{};
    std::array<int32_t,16> iv{};
    std::array<uint32_t,16> uv{};
    std::array<float,16> fv{};
    switch(v.type){
    case format::r32_typeless:
        rt->get_uniform_value_bool(h,bv.data(),count,index);
        for(size_t i=0;i<count;++i)v.values[i]=bv[i]?1:0;break;
    case format::r32_sint:case format::r16_sint:
        rt->get_uniform_value_int(h,iv.data(),count,index);
        for(size_t i=0;i<count;++i)v.values[i]=iv[i];break;
    case format::r32_uint:case format::r16_uint:
        rt->get_uniform_value_uint(h,uv.data(),count,index);
        for(size_t i=0;i<count;++i)v.values[i]=uv[i];break;
    case format::r32_float:case format::r16_float:
        rt->get_uniform_value_float(h,fv.data(),count,index);
        for(size_t i=0;i<count;++i)v.values[i]=fv[i];break;
    default:return false;
    }
    return std::all_of(v.values.begin(),v.values.end(),[](double x){return std::isfinite(x);});
}
static bool sameUniformShape(const UniformValue& a,const UniformValue& b) {
    return a.type==b.type&&a.rows==b.rows&&a.cols==b.cols&&a.arrays==b.arrays;
}
// Take this snapshot only at capture boundaries, never per GPU submission.
static bool profileSnapshot(effect_runtime* rt,const std::string& effect,UniformChanges& uniforms,std::map<TechniqueKey,bool>& techniques){
    uniforms.clear();techniques.clear();bool ok=true;
    rt->enumerate_uniform_variables(effect.c_str(),[&](effect_runtime*,effect_uniform_variable h){
        UniformValue shape;
        if(!ok||!uniformInfo(rt,h,shape))return;
        char n[513]={};size_t ns=sizeof(n);rt->get_uniform_variable_name(h,n,&ns);
        if(!n[0]||ns>=sizeof(n)||std::max(1u,shape.arrays)>4096u-uniforms.size()){ok=false;return;}
        for(uint32_t i=0;i<std::max(1u,shape.arrays);++i){
            UniformKey key{effect,n,i};UniformValue v;
            if(!readUniform(rt,key,v)||!uniforms.emplace(key,std::move(v)).second){ok=false;return;}
        }
    });
    rt->enumerate_techniques(nullptr,[&](effect_runtime*,effect_technique h){
        if(!ok)return;
        char e[513]={},n[513]={};size_t es=sizeof(e),ns=sizeof(n);
        rt->get_technique_effect_name(h,e,&es);rt->get_technique_name(h,n,&ns);
        if(!e[0]||!n[0]||es>=sizeof(e)||ns>=sizeof(n)||techniques.size()>=4096||
           !techniques.emplace(TechniqueKey{e,n},rt->get_technique_state(h)).second)ok=false;
    });
    return ok;
}
static bool verifyProfileSnapshot(effect_runtime* rt,const LocalControl& c){
    UniformChanges uniforms;std::map<TechniqueKey,bool> techniques;
    if(!profileSnapshot(rt,c.profileEffect,uniforms,techniques)||techniques!=c.profileTechniques||uniforms.size()!=c.profileUniforms.size())return false;
    for(const auto& item:c.profileUniforms){
        auto it=uniforms.find(item.first);
        if(it==uniforms.end()||!sameUniformShape(it->second,item.second)||it->second.values!=item.second.values)return false;
    }
    return true;
}
static bool normalizeUniform(UniformValue& v) {
    if(v.values.size()!=size_t(v.rows)*v.cols)return false;
    for(double& x:v.values){
        if(!std::isfinite(x))return false;
        switch(v.type){
        case format::r32_typeless:if(x!=0&&x!=1)return false;break;
        case format::r32_sint:case format::r16_sint:
            if(std::floor(x)!=x||x<double(std::numeric_limits<int32_t>::min())||x>double(std::numeric_limits<int32_t>::max()))return false;break;
        case format::r32_uint:case format::r16_uint:
            if(std::floor(x)!=x||x<0||x>double(std::numeric_limits<uint32_t>::max()))return false;break;
        case format::r32_float:case format::r16_float:
            if(std::abs(x)>double(std::numeric_limits<float>::max()))return false;
            x=double(float(x));break;
        default:return false;
        }
    }
    return true;
}
static bool writeUniform(effect_runtime* rt,const UniformKey& key,UniformValue v) {
    auto h=rt->find_uniform_variable(std::get<0>(key).c_str(),std::get<1>(key).c_str());
    const uint32_t index=std::get<2>(key);
    UniformValue current;
    if(!uniformInfo(rt,h,current)||!sameUniformShape(current,v)||index>=std::max(1u,v.arrays)||!normalizeUniform(v))return false;
    const size_t count=v.values.size();
    std::array<bool,16> bv{};
    std::array<int32_t,16> iv{};
    std::array<uint32_t,16> uv{};
    std::array<float,16> fv{};
    switch(v.type){
    case format::r32_typeless:
        for(size_t i=0;i<count;++i)bv[i]=v.values[i]!=0;
        rt->set_uniform_value_bool(h,bv.data(),count,index);break;
    case format::r32_sint:case format::r16_sint:
        for(size_t i=0;i<count;++i)iv[i]=int32_t(v.values[i]);
        rt->set_uniform_value_int(h,iv.data(),count,index);break;
    case format::r32_uint:case format::r16_uint:
        for(size_t i=0;i<count;++i)uv[i]=uint32_t(v.values[i]);
        rt->set_uniform_value_uint(h,uv.data(),count,index);break;
    case format::r32_float:case format::r16_float:
        for(size_t i=0;i<count;++i)fv[i]=float(v.values[i]);
        rt->set_uniform_value_float(h,fv.data(),count,index);break;
    default:return false;
    }
    return readUniform(rt,key,current)&&sameUniformShape(current,v)&&current.values==v.values;
}
static bool restoreUniforms(effect_runtime* rt,UniformChanges& originals) {
    bool ok=true;
    for(auto it=originals.begin();it!=originals.end();){
        if(writeUniform(rt,it->first,it->second))it=originals.erase(it);
        else{ok=false;++it;}
    }
    return ok;
}
static bool restoreJobSettings(effect_runtime* rt,LocalControl& c) {
    return restoreUniforms(rt,c.jobOriginal);
}
static bool restoreTechniques(effect_runtime* rt,LocalControl& c) {
    bool ok=true;
    for(auto it=c.originalTechniques.begin();it!=c.originalTechniques.end();){
        const auto h=rt->find_technique(it->first.first.c_str(),it->first.second.c_str());
        if(h.handle){
            rt->set_technique_state(h,it->second);
            if(rt->get_technique_state(h)==it->second){it=c.originalTechniques.erase(it);continue;}
        }
        ok=false;++it;
    }
    return ok;
}
static std::string hexName(const std::string& name) {
    static const char digits[]="0123456789abcdef";
    std::string out;out.reserve(name.size()*2);
    for(unsigned char x:name){out+=digits[x>>4];out+=digits[x&15];}
    return out;
}
static bool unhexName(const std::string& encoded,std::string& name) {
    if(encoded.empty()||encoded.size()>1024||encoded.size()%2)return false;
    auto digit=[](char x)->int {return x>='0'&&x<='9'?x-'0':x>='a'&&x<='f'?x-'a'+10:-1;};
    name.clear();
    for(size_t i=0;i<encoded.size();i+=2){
        int a=digit(encoded[i]),b=digit(encoded[i+1]);
        if(a<0||b<0)return false;
        int x=a*16+b;
        if(x<32||x==127)return false;
        name+=char(x);
    }
    return true;
}
static bool universalControl(effect_runtime* rt,LocalControl& c,const std::string& op,std::istream& in) {
    const bool genericConfig=op=="config_read"||op=="config_write";
    const bool configOp=genericConfig||op=="config_get"||op=="config_set"||op=="config_reload";
    if(!configOp&&op!="uniform_metadata"&&op!="techniques"&&op!="uniforms"&&op!="technique_set"&&op!="uniform_get"&&op!="uniform_set"&&op!="effects_set")return false;
    if(c.pair||c.pairPreparing||c.measurementActive||c.measurementPrepared||c.measurementIdleMode||!c.jobOriginal.empty()){
        respond(c,false,"ReShade control unavailable during comparison or measurement");return true;
    }
    std::string effect,name,encoded,extra;
    if(configOp){
        if(op!="config_get"&&op!="config_read"&&bridgeCompilePreset&&bridgeCompilePreset(rt,8,nullptr,nullptr,0,nullptr,nullptr)!=1){
            respond(c,false,"Clear temporary preprocessor definitions before configuration changes");return true;
        }
        if(!bridgeConfig){respond(c,false,"Matching runtime configuration ABI required");return true;}
        if(op!="config_get"&&op!="config_read"&&(c.scoped||!c.original.empty()||!c.originalTechniques.empty()||c.originalEffectsCaptured)){
            respond(c,false,"Restore temporary ReShade overrides before configuration changes");return true;
        }
        if(genericConfig){
            if(!bridgeConfigValues){respond(c,false,"Matching generic runtime configuration ABI required");return true;}
            if(!(in>>encoded)||!unhexName(encoded,effect)||!(in>>encoded)||!unhexName(encoded,name)){
                respond(c,false,"Invalid ReShade control request");return true;
            }
            const bool write=op=="config_write";
            std::vector<std::string> values;
            std::vector<const char*> ptrs;
            if(write){
                size_t count=0;
                if(!(in>>count)||count==0||count>64){respond(c,false,"Invalid ReShade control request");return true;}
                for(size_t i=0;i<count;++i){
                    std::string value;
                    if(!(in>>encoded)||(encoded!="-"&&!unhexName(encoded,value))){
                        respond(c,false,"Invalid ReShade control request");return true;
                    }
                    values.push_back(std::move(value));
                }
                for(const auto& value:values)ptrs.push_back(value.c_str());
            }
            if(in>>extra){respond(c,false,"Invalid ReShade control request");return true;}
            char buffer[8192]={};size_t size=sizeof(buffer);
            const int result=bridgeConfigValues(rt,write,effect.c_str(),name.c_str(),ptrs.data(),ptrs.size(),buffer,&size);
            if(result==2){
                c.action="config_wait";c.deadline=Clock::now()+std::chrono::seconds(120);return true;
            }
            if(result==8&&!write){respond(c,true,"config_missing");return true;}
            if(result==1){
                if(write){respond(c,true,"ReShade config applied");return true;}
                std::vector<std::string> decoded;
                for(size_t i=0;i<size;){
                    const size_t n=std::strlen(buffer+i);
                    if(n>=size-i){respond(c,false,"Invalid ReShade control request");return true;}
                    decoded.emplace_back(buffer+i,n);i+=n+1;
                }
                std::string message="config_values "+std::to_string(decoded.size());
                for(const auto& value:decoded)message+=" "+(value.empty()?std::string("-"):hexName(value));
                respond(c,true,message);return true;
            }
            respond(c,false,result==3?"ReShade runtime is busy":result==6?"Save or discard unsaved preset changes first":
                result==9?"Configuration outside authorized runtime scope":"Invalid ReShade control request");return true;
        }
        unsigned value=0,action=op=="config_get"?0u:op=="config_set"?1u:2u;
        if(action==2){
            if(in>>extra){
                if(extra!="0"&&extra!="1"){respond(c,false,"Invalid ReShade control request");return true;}
                if(extra=="1")action=4;
            }
            if(action==4&&bridgeConfig(rt,5,nullptr,nullptr,nullptr)!=1){
                respond(c,false,"Matching runtime cache cleanup ABI required");return true;
            }
        }else if(!(in>>encoded)||!unhexName(encoded,effect)||!(in>>encoded)||!unhexName(encoded,name)){
            respond(c,false,"Invalid ReShade control request");return true;
        }
        if((action==1&&!(in>>value))||(in>>extra)){respond(c,false,"Invalid ReShade control request");return true;}
        const int result=bridgeConfig(rt,action,effect.c_str(),name.c_str(),&value);
        if(result==2||result==7){
            c.action=result==7?"config_wait_cache_disabled":action==4?"config_wait_clean":"config_wait";
            c.deadline=Clock::now()+std::chrono::seconds(120);return true;
        }
        if(result==1){
            respond(c,true,action==0?"config_value "+std::to_string(value):"ReShade config applied");return true;
        }
        respond(c,false,result==3?"ReShade runtime is busy":result==6?"Save or discard unsaved preset changes first":"Unsupported ReShade configuration setting or value");return true;
    }
    if(op=="effects_set"){
        int enabled=-1;
        if(!(in>>enabled)||(in>>extra)||(enabled!=0&&enabled!=1)){respond(c,false,"Invalid ReShade control request");return true;}
        const bool previous=rt->get_effects_state();
        if(!c.originalEffectsCaptured){c.originalEffectsCaptured=true;c.originalEffectsState=previous;}
        rt->set_effects_state(enabled!=0);
        const bool ok=rt->get_effects_state()==(enabled!=0);
        if(!ok)rt->set_effects_state(previous);
        else if(c.scoped){c.scopeEffectsSet=true;c.scopeEffectsState=enabled!=0;}
        respond(c,ok,ok?"ReShade control applied":"ReShade control readback mismatch");return true;
    }
    if(op!="techniques"&&(!(in>>encoded)||!unhexName(encoded,effect))){
        respond(c,false,"Invalid ReShade control request");return true;
    }
    if(op=="techniques"||op=="uniforms"){
        uint32_t offset=0;
        if(!(in>>offset)||(in>>extra)){respond(c,false,"Invalid ReShade control request");return true;}
        std::ostringstream records;uint64_t total=0,shown=0;
        constexpr uint64_t pageSize=8;
        if(op=="techniques"){
            rt->enumerate_techniques(nullptr,[&](effect_runtime*,effect_technique h){
                char e[513]={},n[513]={};
                size_t es=sizeof(e),ns=sizeof(n);
                rt->get_technique_effect_name(h,e,&es);rt->get_technique_name(h,n,&ns);
                if(!e[0]||!n[0]||es>=sizeof(e)||ns>=sizeof(n))return;
                if(total++<offset||shown>=pageSize)return;
                records<<' '<<hexName(e)<<','<<hexName(n)<<','<<int(rt->get_technique_state(h));++shown;
            });
        }else{
            rt->enumerate_uniform_variables(effect.c_str(),[&](effect_runtime*,effect_uniform_variable h){
                UniformValue v;
                if(!uniformInfo(rt,h,v))return;
                char n[513]={};size_t ns=sizeof(n);rt->get_uniform_variable_name(h,n,&ns);
                if(!n[0]||ns>=sizeof(n))return;
                if(total++<offset||shown>=pageSize)return;
                records<<' '<<hexName(n)<<','<<uniformKind(v.type)<<','<<v.rows<<','<<v.cols<<','<<v.arrays;++shown;
            });
        }
        const auto message="catalog "+std::to_string(total)+" "+std::to_string(uint64_t(offset)+shown)+records.str();
        if(message.size()>32000)respond(c,false,"ReShade catalog response too large");
        else respond(c,true,message);
        return true;
    }
    if(!(in>>encoded)||!unhexName(encoded,name)){respond(c,false,"Invalid ReShade control request");return true;}
    if(op=="uniform_metadata"){
        uint32_t index=0;
        if(!(in>>index)||(in>>extra)){respond(c,false,"Invalid ReShade control request");return true;}
        UniformValue v;
        if(!readUniform(rt,UniformKey{effect,name,index},v)){respond(c,false,"ReShade uniform not found or not editable");return true;}
        const auto h=rt->find_uniform_variable(effect.c_str(),name.c_str());
        std::ostringstream out;out.imbue(std::locale::classic());out<<std::setprecision(17);
        out<<"metadata "<<uniformKind(v.type)<<' '<<v.rows<<' '<<v.cols<<' '<<v.arrays<<' '<<v.values.size();
        for(double x:v.values)out<<' '<<x;
        for(const char* key:{"ui_label","ui_type","ui_category","ui_tooltip","ui_items"}){
            char buf[2048]={};size_t size=sizeof(buf);
            if(rt->get_annotation_string_from_uniform_variable(h,key,buf,&size)&&size<sizeof(buf)){
                // ui_items may contain embedded NUL separators; preserve them.
                std::string value(buf,size);while(!value.empty()&&value.back()=='\0')value.pop_back();
                if(!value.empty())out<<' '<<key<<'='<<hexName(value);
            }
        }
        for(const char* key:{"ui_min","ui_max","ui_step"}){
            float value=0;
            if(rt->get_annotation_float_from_uniform_variable(h,key,&value,1)&&std::isfinite(value))
                out<<' '<<key<<'='<<value;
        }
        if(out.str().size()>32000)respond(c,false,"ReShade catalog response too large");
        else respond(c,true,out.str());
        return true;
    }
    if(op=="technique_set"){
        int enabled=-1;
        if(!(in>>enabled)||(in>>extra)||(enabled!=0&&enabled!=1)){respond(c,false,"Invalid ReShade control request");return true;}
        auto h=rt->find_technique(effect.c_str(),name.c_str());
        if(!h.handle){respond(c,false,"ReShade technique not found");return true;}
        const bool previous=rt->get_technique_state(h);
        c.originalTechniques.emplace(TechniqueKey{effect,name},previous);
        rt->set_technique_state(h,enabled!=0);
        const bool ok=rt->get_technique_state(h)==(enabled!=0);
        if(!ok)rt->set_technique_state(h,previous);
        else if(c.scoped)c.scopeTechniques[TechniqueKey{effect,name}]=enabled!=0;
        respond(c,ok,ok?"ReShade control applied":"ReShade control readback mismatch");return true;
    }
    uint32_t index=0;
    if(!(in>>index)){respond(c,false,"Invalid ReShade control request");return true;}
    const UniformKey key{effect,name,index};
    UniformValue old;
    if(!readUniform(rt,key,old)){respond(c,false,"ReShade uniform not found or not editable");return true;}
    if(op=="uniform_get"){
        if(in>>extra){respond(c,false,"Invalid ReShade control request");return true;}
        std::ostringstream out;out.imbue(std::locale::classic());out<<std::setprecision(17)<<"values";
        for(double x:old.values)out<<' '<<x;
        respond(c,true,out.str());return true;
    }
    size_t count=0;
    if(!(in>>count)||count!=old.values.size()){respond(c,false,"ReShade uniform type or shape mismatch");return true;}
    UniformValue next=old;
    for(double& x:next.values)if(!(in>>x)){respond(c,false,"Invalid ReShade control request");return true;}
    if((in>>extra)||!normalizeUniform(next)){respond(c,false,"ReShade uniform type or shape mismatch");return true;}
    c.original.emplace(key,old);
    const bool ok=writeUniform(rt,key,next);
    if(!ok)writeUniform(rt,key,old);
    else if(c.scoped)c.scopeExpected[key]=next;
    respond(c,ok,ok?"ReShade control applied":"ReShade control readback mismatch");return true;
}
static bool allMeasurementTechniquesDisabled(effect_runtime* rt) {
    // A missing target can mean effects are loading; never accept an empty
    // enumeration as proof of a ready, shader-free runtime.
    if(!rt->find_technique(TargetEffect,TargetTechnique).handle)return false;
    bool ok=true;
    rt->enumerate_techniques(nullptr,[&](effect_runtime*,effect_technique h){
        if(rt->get_technique_state(h))ok=false;
    });
    return ok;
}
static bool restoreMeasurementIdle(effect_runtime* rt,LocalControl& c) {
    auto h=rt->find_technique(TargetEffect,TargetTechnique);
    if(!h.handle)return false;
    if(rt->get_technique_state(h))rt->set_technique_state(h,false);
    if(rt->get_effects_state()!=c.measurementOriginalEffects)
        rt->set_effects_state(c.measurementOriginalEffects);
    return allMeasurementTechniquesDisabled(rt)&&rt->get_effects_state()==c.measurementOriginalEffects;
}
static bool endMeasurement(effect_runtime* rt,LocalControl& c) {
    if(!c.measurementActive&&!c.measurementPrepared)return true;
    // Restore job uniforms before disabling the only technique we enabled.
    const bool settingsOk=restoreJobSettings(rt,c);
    auto h=rt->find_technique(TargetEffect,TargetTechnique);
    if(h.handle&&c.measurementPrepared)rt->set_technique_state(h,false);
    if(rt->get_effects_state()!=c.measurementOriginalEffects)
        rt->set_effects_state(c.measurementOriginalEffects);
    c.measurementActive=false;c.measurementRaw=false;c.measurementPrepared=false;c.measurementSettings.clear();
    return settingsOk&&allMeasurementTechniquesDisabled(rt)&&rt->get_effects_state()==c.measurementOriginalEffects;
}
// A test scope owns its own undo journal. The surrounding session's
// original values remain intact, even if a test overrides the same uniform.
static bool verifyScope(effect_runtime* rt,const LocalControl& c) {
    if(!c.scoped||c.reloadGeneration!=c.scopeGeneration)return false;
    for(const auto& item:c.scopeExpected){
        UniformValue current;
        if(!readUniform(rt,item.first,current)||!sameUniformShape(current,item.second)||current.values!=item.second.values)return false;
    }
    for(const auto& item:c.scopeTechniques){
        const auto h=rt->find_technique(item.first.first.c_str(),item.first.second.c_str());
        if(!h.handle||rt->get_technique_state(h)!=item.second)return false;
    }
    return !c.scopeEffectsSet||rt->get_effects_state()==c.scopeEffectsState;
}
static bool endScope(effect_runtime* rt,LocalControl& c) {
    if(!c.scoped)return true;
    bool ok=restoreJobSettings(rt,c);
    if(!restoreUniforms(rt,c.original))ok=false;
    if(!restoreTechniques(rt,c))ok=false;
    if(c.originalEffectsCaptured){
        rt->set_effects_state(c.originalEffectsState);
        if(rt->get_effects_state()==c.originalEffectsState)c.originalEffectsCaptured=false;
        else ok=false;
    }
    if(!ok)return false; // keep the undo journal for a retry
    c.original.swap(c.sessionOriginal);
    c.originalTechniques.swap(c.sessionTechniques);
    c.originalEffectsCaptured=c.sessionEffectsCaptured;
    c.originalEffectsState=c.sessionEffectsState;
    c.sessionEffectsCaptured=false;c.scoped=false;
    c.scopeExpected.clear();c.scopeTechniques.clear();c.scopeEffectsSet=false;
    return true;
}
static bool restoreSettings(effect_runtime* rt,LocalControl& c) {
    bool ok=endMeasurement(rt,c);
    if(!endScope(rt,c))return false;
    if(!restoreJobSettings(rt,c))ok=false;
    if(!restoreUniforms(rt,c.original))ok=false;
    if(!restoreTechniques(rt,c))ok=false;
    if(c.originalEffectsCaptured){
        rt->set_effects_state(c.originalEffectsState);
        if(rt->get_effects_state()==c.originalEffectsState)c.originalEffectsCaptured=false;
        else ok=false;
    }
    return ok;
}
static bool readPairUniforms(effect_runtime* rt,const char* effect,PairUniforms& out) {
    bool ok=true;out.clear();
    rt->enumerate_uniform_variables(effect,[&](effect_runtime*,effect_uniform_variable h) {
        char source[256]={};
        if(rt->get_annotation_string_from_uniform_variable(h,"source",source)&&source[0])return;
        char name[256]={};rt->get_uniform_variable_name(h,name);
        format type=format::unknown;uint32_t rows=0,cols=0,arr=0;
        rt->get_uniform_variable_type(h,&type,&rows,&cols,&arr);
        if(rows!=1||cols!=1||arr!=0||!name[0]){ok=false;return;}
        double v=0;
        switch(type){
        case format::r32_typeless:v=settingValue(rt,h,'b');break;
        case format::r32_sint:v=settingValue(rt,h,'i');break;
        case format::r32_float:v=settingValue(rt,h,'f');break;
        case format::r32_uint:{uint32_t x=0;rt->get_uniform_value_uint(h,&x,1);v=x;break;}
        default:ok=false;return;
        }
        if(!std::isfinite(v)||!out.emplace(name,PairUniform{type,v}).second)ok=false;
    });
    return ok&&!out.empty();
}
// Diagnostic identifiers are never taken from an arbitrary path or message.
// The bridge accepts only known X36 uniform names for schema diagnostics.
static std::string uniformMismatch(const PairUniforms& current,const PairUniforms& desired,bool values) {
    for(const auto& item:desired){
        const auto it=current.find(item.first);
        if(it==current.end())return "missing:"+item.first;
        if(it->second.type!=item.second.type)return "type:"+item.first;
        if(values&&std::abs(it->second.value-item.second.value)>1e-5)return "value:"+item.first;
    }
    for(const auto& item:current)if(!desired.count(item.first))return "extra:"+item.first;
    return {};
}
static bool samePairUniforms(const PairUniforms& a,const PairUniforms& b,bool values) {
    if(a.size()!=b.size())return false;
    for(const auto& item:a){
        const auto it=b.find(item.first);
        if(it==b.end()||it->second.type!=item.second.type)return false;
        if(values&&std::abs(it->second.value-item.second.value)>1e-5)return false;
    }
    return true;
}
static bool applyPairUniforms(effect_runtime* rt,const char* effect,const PairUniforms& desired) {
    PairUniforms current;
    if(!readPairUniforms(rt,effect,current)||!samePairUniforms(current,desired,false))return false;
    for(const auto& item:desired){
        // Avoid needless writes to an already matching value, including
        // controls guarded by add-ons. Re-read all values at the end.
        if(std::abs(current.at(item.first).value-item.second.value)<=1e-5)continue;
        const auto h=rt->find_uniform_variable(effect,item.first.c_str());
        if(!h.handle)return false;
        const double v=item.second.value;
        switch(item.second.type){
        case format::r32_typeless:{bool x=v!=0;rt->set_uniform_value_bool(h,&x,1);break;}
        case format::r32_sint:{int32_t x=int32_t(v);rt->set_uniform_value_int(h,&x,1);break;}
        case format::r32_float:{float x=float(v);rt->set_uniform_value_float(h,&x,1);break;}
        case format::r32_uint:{uint32_t x=uint32_t(v);rt->set_uniform_value_uint(h,&x,1);break;}
        default:return false;
        }
    }
    return readPairUniforms(rt,effect,current)&&samePairUniforms(current,desired,true);
}
static std::string pairUniformProblem(effect_runtime* rt,const char* effect,const PairUniforms& desired,bool values) {
    PairUniforms current;
    if(!readPairUniforms(rt,effect,current))return "unavailable";
    return uniformMismatch(current,desired,values);
}
static std::map<std::string,std::string> pairDefinitions(effect_runtime* rt,const char* effect) {
    std::map<std::string,std::string> result;
    size_t size=0;
    rt->get_preprocessor_definition_for_effect(effect,nullptr,nullptr,&size);
    if(!size||size>65536)return result;
    std::vector<char> names(size,0);
    rt->get_preprocessor_definition_for_effect(effect,nullptr,names.data(),&size);
    for(const char* p=names.data();*p;p+=std::strlen(p)+1){
        size_t n=0;
        if(!rt->get_preprocessor_definition_for_effect(effect,p,nullptr,&n)||!n||n>65536)continue;
        std::vector<char> value(n,0);
        if(rt->get_preprocessor_definition_for_effect(effect,p,value.data(),&n))result.emplace(p,value.data());
    }
    return result;
}
static bool inheritedPairDefinitions(effect_runtime* rt) {
    return bridgeCompilePreset && bridgeCompilePreset(rt,10,nullptr,nullptr,0,nullptr,nullptr)==1;
}
static bool onlyMeasurementTarget(effect_runtime* rt,bool raw) {
    auto h=rt->find_technique(TargetEffect,TargetTechnique);
    if(raw)return allMeasurementTechniquesDisabled(rt);
    if(!h.handle||!rt->get_effects_state()||!rt->get_technique_state(h))return false;
    bool ok=true;
    rt->enumerate_techniques(nullptr,[&](effect_runtime*,effect_technique t){
        if(rt->get_technique_state(t)&&(raw||t.handle!=h.handle))ok=false;
    });
    return ok;
}
static bool verifyMeasurement(effect_runtime* rt,State& s) {
    auto& c=s.control;
    if(!c.measurementActive||s.overlay||c.reloadGeneration!=c.measurementGeneration||
       !onlyMeasurementTarget(rt,c.measurementRaw))return false;
    if(c.measurementRaw)return rt->get_effects_state()==c.measurementOriginalEffects;
    PairUniforms current;
    return s.baselineRendered&&readPairUniforms(rt,TargetEffect,current)&&
           samePairUniforms(current,c.measurementSettings,true);
}
static bool onlyPairEnabled(effect_runtime* rt,LocalControl& c) {
    auto a=rt->find_technique(TargetEffect,TargetTechnique),b=rt->find_technique(CandidateEffect,CandidateTechnique);
    if(!a.handle||!b.handle||!rt->get_effects_state())return false;
    bool ok=true;
    rt->enumerate_techniques(nullptr,[&](effect_runtime*,effect_technique h){
        if(rt->get_technique_state(h)&&h.handle!=(c.variant=='A'?a.handle:b.handle))ok=false;
    });
    return ok&&rt->get_technique_state(c.variant=='A'?a:b)&&!rt->get_technique_state(c.variant=='A'?b:a);
}
static bool selectPair(effect_runtime* rt,LocalControl& c,char variant) {
    auto a=rt->find_technique(TargetEffect,TargetTechnique),b=rt->find_technique(CandidateEffect,CandidateTechnique);
    if(!a.handle||!b.handle)return false;
    // Resolve both handles before enabling a not-yet-created technique.
    // ReShade's enable_technique queues first-time GPU creation, making
    // runtime::is_loading() true. find/enumerate APIs then return no
    // handles until the queue drains, even though the toggle succeeded.
    // get_technique_state on the already resolved handles remains valid.
    const auto previous=variant=='A'?b:a;
    const auto next=variant=='A'?a:b;
    rt->set_technique_state(previous,false);
    rt->set_technique_state(next,true);
    c.variant=variant;c.renderSeen=false;
    // Full exclusive-state verification is deferred until the technique
    // really renders; never accept a measurement on this check alone.
    return !rt->get_technique_state(previous)&&rt->get_technique_state(next);
}
static bool endPair(effect_runtime* rt,LocalControl& c) {
    if(!c.pair&&!c.pairPreparing&&c.variant=='A')return true;
    const auto b=rt->find_technique(CandidateEffect,CandidateTechnique);
    if(b.handle)rt->set_technique_state(b,false);
    const auto a=rt->find_technique(TargetEffect,TargetTechnique);
    if(a.handle)rt->set_technique_state(a,true);
    c.variant='A';
    const bool ok=a.handle&&rt->get_technique_state(a)&&(!b.handle||!rt->get_technique_state(b))
        &&(c.pairSettings.empty()||applyPairUniforms(rt,TargetEffect,c.pairMatrixOriginal.empty()?c.pairSettings:c.pairMatrixOriginal));
    if(ok){c.pair=false;c.pairPreparing=false;c.pairInvalid=false;c.pairSettings.clear();c.pairMatrixOriginal.clear();}
    else c.pairInvalid=true;
    return ok;
}
static bool verifyPair(effect_runtime* rt,LocalControl& c) {
    if(!c.pair||c.pairInvalid||c.reloadGeneration!=c.pairGeneration||!onlyPairEnabled(rt,c))return false;
    PairUniforms a,b;
    return readPairUniforms(rt,TargetEffect,a)&&readPairUniforms(rt,CandidateEffect,b)
        &&samePairUniforms(a,c.pairSettings,true)&&samePairUniforms(b,c.pairSettings,true);
}
static void releaseControl(effect_runtime* rt,State& s,bool restore=true) {
    auto& c=s.control;
    if(c.session.empty())return;
    if(bridgeCompilePreset)bridgeCompilePreset(rt,3,nullptr,nullptr,0,nullptr,nullptr);
    if(s.recording)stop(s);
    if(restore){
        if(c.pair||c.pairPreparing||c.variant=='B')endPair(rt,c);
        restoreSettings(rt,c);
    }
    if(c.pending)respond(c,false,"Local lease ended");
    s.seconds=c.originalSeconds;
    c.retired=c.session;c.session.clear();c.dir.clear();c.action.clear();c.last=0;c.pending=0;
    effect_runtime* expected=rt;localOwner.compare_exchange_strong(expected,nullptr);
}
static void controlTick(effect_runtime* rt,State& s,Clock::time_point now) {
    auto& c=s.control;
    // Poll local IPC rapidly only during pair preparation/transitions.
    // During timed capture retain the previous low-frequency disk polling.
    // Advance render-confirmation and warmup state on every present.
    const bool pollDue=now>=c.poll;
    if(pollDue){
    const bool fast=(c.pair||c.pairPreparing)&&!s.recording&&!s.draining&&c.action!="warmup";
    c.poll=now+std::chrono::milliseconds(fast?50:250);
    if(c.pair&&!onlyPairEnabled(rt,c))c.pairInvalid=true;
    const auto root=ipcRoot();if(root.empty())return;
    std::string sid;uint64_t pid=0,expiry=0;
    {std::ifstream lease(root/L"lease.txt");lease>>sid>>pid>>expiry;}
    const uint64_t epoch=unixSeconds();
    const bool live=sessionId(sid)&&pid==GetCurrentProcessId()&&expiry>epoch&&expiry<=epoch+60;
    if(!live||(!c.session.empty()&&sid!=c.session)) {
        releaseControl(rt,s);return;
    }
    if(c.session.empty()) {
        if(sid==c.retired||s.recording||s.draining)return;
        effect_runtime* expected=nullptr;
        if(!localOwner.compare_exchange_strong(expected,rt))return;
        c.session=sid;c.dir=root/sid;c.last=0;c.originalSeconds=s.seconds;
        c.original.clear();
        c.jobOriginal.clear();
        c.originalTechniques.clear();
        c.originalEffectsCaptured=false;c.originalEffectsState=true;
        c.scoped=false;c.sessionOriginal.clear();c.sessionTechniques.clear();c.sessionEffectsCaptured=false;
        c.measurementIdleMode=false;c.measurementPrepared=false;c.measurementActive=false;
        if(!reply(c.dir/L"ready.txt","ready\n")){releaseControl(rt,s);return;}
    }
    // Local shutdown may supersede a busy profiling/reload request.
    // The bridge restores the original file before asking for shutdown.
    {
        std::error_code ec;
        const auto file=c.dir/L"command.txt";
        const auto size=fs::file_size(file,ec);
        if(!ec&&size<=4096) {
            std::ifstream in(file);
            uint64_t seq=0;std::string op,extra;int reloadOriginal=0;
            if((in>>seq>>op)&&seq>c.last&&op=="shutdown"&&
               (in>>reloadOriginal)&&!(in>>extra)&&(reloadOriginal==0||reloadOriginal==1)) {
                if(bridgeCompilePreset)bridgeCompilePreset(rt,3,nullptr,nullptr,0,nullptr,nullptr);
                if(c.pending)respond(c,false,"Cancelled by local shutdown");
                c.last=seq;c.pending=seq;c.action="shutdown";c.deadline=now+std::chrono::seconds(30);
                if(s.recording||s.draining)save(rt,s,"bridge shutdown");
                const bool measurementRestored=endMeasurement(rt,c);
                const bool pairRestored=endPair(rt,c);
                if(!pairRestored){
                    restoreSettings(rt,c);
                    respond(c,false,"Pair restoration not confirmed; restart game or reload ReShade");
                    releaseControl(rt,s,false);return;
                }
                if(reloadOriginal) {
                    c.action="shutdown_reload";c.reloadSeen=false;c.renderSeen=false;
                    rt->reload_effect_next_frame(rt->find_technique(TargetEffect,TargetTechnique).handle?TargetEffect:nullptr);
                } else {
                    const bool ok=restoreSettings(rt,c)&&(!c.measurementIdleMode||(measurementRestored&&allMeasurementTechniquesDisabled(rt)));
                    respond(c,ok,ok?"Original settings restored; bridge closed":"Some original settings could not be restored");
                    releaseControl(rt,s,false);
                }
                return;
            }
        }
    }
    // Pair cleanup can supersede an in-flight capture, even on cancellation.
    {
        std::ifstream in(c.dir/L"command.txt");uint64_t seq=0;std::string op,extra;
        if((in>>seq>>op)&&seq>c.last&&op=="pair_end"&&!(in>>extra)){
            if(c.pending)respond(c,false,"Cancelled by pair cleanup");
            c.last=seq;c.pending=seq;
            if(s.recording||s.draining)save(rt,s,"pair cleanup");
            const bool ok=endPair(rt,c);
            respond(c,ok,ok?"Baseline technique and settings restored":"Baseline restoration not verified");
            return;
        }
    }
    // A scoped job cleanup can supersede an in-flight capture, as pair_end
    // can. Do not allow arbitrary commands to interrupt a capture.
    {
        std::ifstream in(c.dir/L"command.txt");uint64_t seq=0;std::string op,extra;
        if((in>>seq>>op)&&seq>c.last&&op=="scope_end"&&!(in>>extra)&&c.scoped){
            if(c.pending)respond(c,false,"Cancelled by scope cleanup");
            c.last=seq;c.pending=seq;
            if(s.recording||s.draining)save(rt,s,"scope cleanup");
            const bool ok=endScope(rt,c);
            respond(c,ok,ok?"Job scope restored":"Job scope restoration not verified");return;
        }
    }
    } // local IPC polling
    if(!pollDue&&(c.session.empty()||!c.pending))return;
    if(c.pending) {
        if(c.action=="pair_load"||c.action=="pair_prime_b"||c.action=="pair_confirm_b"||
           c.action=="pair_prime_a"||c.action=="pair_confirm_a"||c.action=="pair_select"||c.action=="pair_window"){
            if(now>=c.deadline){respond(c,false,"Pair preparation/switch timed out; inspect diagnostics and effect loading settings");return;}
            if(!c.renderSeen)return;
            if(c.action=="pair_load"){
                if(!c.reloadSeen)return;
                if(!inheritedPairDefinitions(rt)&&pairDefinitions(rt,TargetEffect)!=pairDefinitions(rt,CandidateEffect)){
                    respond(c,false,"Pair compile definitions differ after reload");return;
                }
                if(inheritedPairDefinitions(rt)){
                    char key[130]={};size_t len=sizeof(key);
                    const int check=bridgeCompilePreset(rt,11,CandidateEffect,nullptr,0,key,&len);
                    if(check==3)return;
                    if(check!=1){
                        respond(c,false,check==11?std::string("Pair definition mismatch:")+key:"Pair compiled definitions unavailable");return;
                    }
                }
                auto problem=pairUniformProblem(rt,TargetEffect,c.pairSettings,false);
                if(!problem.empty()){
                    respond(c,false,"Pair baseline schema "+problem);return;
                }
                problem=pairUniformProblem(rt,CandidateEffect,c.pairSettings,false);
                if(!problem.empty()){
                    respond(c,false,"Pair candidate schema "+problem);return;
                }
                if(!applyPairUniforms(rt,TargetEffect,c.pairSettings)){
                    problem=pairUniformProblem(rt,TargetEffect,c.pairSettings,true);
                    respond(c,false,"Pair baseline readback "+(problem.empty()?std::string("unavailable"):problem));return;
                }
                if(!onlyPairEnabled(rt,c)){
                    respond(c,false,"Pair exclusive activation failed");return;
                }
                // A disabled compiled effect need not have created its
                // GPU resources yet. Prime B first if pre-activation
                // writes are not retained, and verify after it renders.
                applyPairUniforms(rt,CandidateEffect,c.pairSettings);
                if(!selectPair(rt,c,'B')){
                    respond(c,false,"Pair candidate activation failed");return;
                }
                c.action="pair_prime_b";return;
            }
            if(c.action=="pair_prime_b"){
                if(!onlyPairEnabled(rt,c)){
                    respond(c,false,"Pair exclusive activation failed");return;
                }
                if(!applyPairUniforms(rt,CandidateEffect,c.pairSettings)){
                    auto problem=pairUniformProblem(rt,CandidateEffect,c.pairSettings,true);
                    respond(c,false,"Pair candidate readback "+(problem.empty()?std::string("unavailable"):problem));return;
                }
                // Let B execute with the verified settings once before
                // switching to A; creation/reload callbacks can change
                // settings while the new effect is first initialized.
                c.renderSeen=false;c.action="pair_confirm_b";return;
            }
            if(c.action=="pair_confirm_b"){
                auto problem=pairUniformProblem(rt,CandidateEffect,c.pairSettings,true);
                if(!problem.empty()){
                    respond(c,false,"Pair candidate readback "+problem);return;
                }
                if(!selectPair(rt,c,'A')){respond(c,false,"Baseline reactivation failed");return;}
                c.action="pair_prime_a";return;
            }
            if(c.action=="pair_prime_a"){
                if(!onlyPairEnabled(rt,c)){
                    respond(c,false,"Pair exclusive activation failed");return;
                }
                if(!applyPairUniforms(rt,TargetEffect,c.pairSettings)){
                    auto problem=pairUniformProblem(rt,TargetEffect,c.pairSettings,true);
                    respond(c,false,"Pair baseline readback "+(problem.empty()?std::string("unavailable"):problem));return;
                }
                c.renderSeen=false;c.action="pair_confirm_a";return;
            }
            if(c.action=="pair_confirm_a"){
                c.pair=true;c.pairPreparing=false;c.pairGeneration=c.reloadGeneration;
                auto problem=pairUniformProblem(rt,TargetEffect,c.pairSettings,true);
                if(!problem.empty()){respond(c,false,"Pair baseline readback "+problem);return;}
                problem=pairUniformProblem(rt,CandidateEffect,c.pairSettings,true);
                if(!problem.empty()){respond(c,false,"Pair candidate readback "+problem);return;}
                if(!onlyPairEnabled(rt,c)){
                    respond(c,false,"Pair exclusive activation failed");return;
                }
                const bool ok=verifyPair(rt,c);
                respond(c,ok,ok?"Both techniques rendered and resident; baseline active":"Pair verification failed");return;
            }
            const bool ok=verifyPair(rt,c);
            if(!ok){respond(c,false,"Pair changed or reloaded unexpectedly");return;}
            if(c.action=="pair_window"){
                if(c.pairReset){
                    // The bridge owns and validates the benchmark HWND. Ask
                    // it to reset the scene, then start warmup on its ack.
                    c.action="pair_reset_wait";
                    c.deadline=now+std::chrono::seconds(15);
                    c.poll=now;
                    if(!reply(c.dir/(std::to_string(c.pending)+".armed"),"armed\n"))
                        respond(c,false,"Could not acknowledge pair window");
                    return;
                }
                c.action="warmup";c.warmup=now+std::chrono::milliseconds(c.pairWarmupMs);
                c.deadline=now+std::chrono::seconds(c.profileSeconds+30);return;
            }
            respond(c,true,"Selected resident technique rendered");return;
        }
        if(c.action=="pair_reset_wait"){
            if(now>=c.deadline){respond(c,false,"Pair scene reset acknowledgement timed out");return;}
            if(!pollDue)return;
            std::ifstream ack(c.dir/(std::to_string(c.pending)+".reset"));
            std::string value,extra;
            if(!(ack>>value))return;
            if(value!="reset"||(ack>>extra)||!verifyPair(rt,c)){
                respond(c,false,"Pair scene reset acknowledgement invalid");return;
            }
            c.action="warmup";c.warmup=now+std::chrono::milliseconds(c.pairWarmupMs);
            c.deadline=now+std::chrono::seconds(c.profileSeconds+30);return;
        }
        if(c.action=="shutdown_reload") {
            const int state=bridgeConfig?bridgeConfig(rt,3,nullptr,nullptr,nullptr):1;
            if(state==4){c.warmup=now+std::chrono::seconds(3);c.renderSeen=false;return;}
            if(c.reloadSeen&&(c.renderSeen||now>=c.warmup)) {
                auto tech=rt->find_technique(TargetEffect,TargetTechnique);
                const bool ok=tech.handle&&restoreSettings(rt,c);
                const bool verified=ok&&(c.measurementIdleMode?restoreMeasurementIdle(rt,c):c.renderSeen);
                respond(c,verified,verified?"Original shader reloaded and settings restored":"Original file restored; reload/render or settings could not be verified");
                releaseControl(rt,s,false);return;
            }
            if(now>=c.deadline) {
                restoreSettings(rt,c);
                respond(c,false,"Shutdown reload timed out");releaseControl(rt,s,false);
            }
            return;
        }
        if(c.action=="compile_wait"||c.action=="compile_clear_wait"||c.action=="preset_wait"||c.action=="compile_recovery_wait"){
            const int result=bridgeConfig(rt,3,nullptr,nullptr,nullptr);
            const bool clearPending=bridgeCompilePreset(rt,8,nullptr,nullptr,0,nullptr,nullptr)!=1;
            const bool clearing=c.action=="compile_clear_wait"||(c.action=="compile_recovery_wait"&&!c.compileRecoveryPreset);
            if(result==4||(clearing&&clearPending)){
                if(now>=c.deadline){
                    if(!c.compileRecoveryPreset)bridgeCompilePreset(rt,3,nullptr,nullptr,0,nullptr,nullptr);
                    respond(c,false,"Compile/preset reload or restoration timed out");
                }
                return;
            }
            if(c.action=="compile_recovery_wait"){
                respond(c,false,result==1?"Compilation failed; previous saved state restored":"Compilation failed; restoration not verified");return;
            }
            if(result==1&&(c.action!="compile_wait"||bridgeCompilePreset(rt,9,nullptr,nullptr,0,nullptr,nullptr)==1)){
                respond(c,true,c.action=="preset_wait"?"Preset loaded and effects reloaded":c.action=="compile_clear_wait"?"Temporary definitions cleared and effects reloaded":"Temporary definitions compiled");return;
            }
            if(c.action=="compile_clear_wait"){
                respond(c,false,"Saved definitions restored but compilation failed");return;
            }
            c.compileRecoveryPreset=c.action=="preset_wait";
            const int restore=bridgeCompilePreset(rt,c.compileRecoveryPreset?6:3,
                c.compileRecoveryPreset?c.compilePreviousPreset.c_str():nullptr,nullptr,0,nullptr,nullptr);
            if(restore==1){respond(c,false,"Compilation failed; previous saved state restored");return;}
            if(restore!=2){respond(c,false,"Compilation failed; restoration not verified");return;}
            c.action="compile_recovery_wait";c.deadline=now+std::chrono::seconds(120);return;
        }
        if(c.action=="config_wait"||c.action=="config_wait_clean"||c.action=="config_wait_cache_disabled"){
            const int result=bridgeConfig(rt,3,nullptr,nullptr,nullptr);
            if(result==1){
                const char* message=c.action=="config_wait_clean"?"ReShade config applied and effects reloaded; native cache cleanup invoked":
                    c.action=="config_wait_cache_disabled"?"ReShade config applied and effects reloaded; cache disabled":
                    "ReShade config applied and effects reloaded";
                respond(c,true,message);return;
            }
            if(result==5){respond(c,false,"ReShade config saved but effect compilation failed");return;}
            if(now>=c.deadline){respond(c,false,"ReShade config saved but reload timed out");return;}
            return;
        }
        if(now>=c.deadline) {
            if((c.action=="profile"||c.action=="profile_phase")&&s.recording)stop(s);
            respond(c,false,c.action=="reload"?(c.reloadSeen?"Reload render unconfirmed":"Reload completion timeout"):"Local operation timed out");return;
        }
        if(c.action=="measurement_reload_idle") {
            const int state=bridgeConfig?bridgeConfig(rt,3,nullptr,nullptr,nullptr):1;
            if(state==4)return;
            if(c.reloadSeen&&restoreMeasurementIdle(rt,c)){
                respond(c,true,"Target reloaded with all techniques disabled");return;
            }
            return;
        }
        if(c.action=="reload") {
            if(!c.reloadSeen)return;
            const int state=bridgeConfig?bridgeConfig(rt,3,nullptr,nullptr,nullptr):1;
            if(state==4){c.warmup=now+std::chrono::seconds(3);c.renderSeen=false;return;}
            if(c.renderSeen){
                respond(c,true,c.cleanRetry?"Target rendered after clean retry":
                    c.attemptedEnable?"Target rendered after reactivation":"Target reloaded and rendered");return;
            }
            const auto tech=rt->find_technique(TargetEffect,TargetTechnique);
            if(!rt->get_effects_state()){respond(c,false,"Reload global effects disabled");return;}
            if(c.benchmarkReload&&tech.handle&&state==1&&!rt->get_technique_state(tech)&&!c.attemptedEnable){
                c.attemptedEnable=true;
                rt->set_technique_state(tech,true);
                c.warmup=now+std::chrono::seconds(3);
                return;
            }
            if(now<c.warmup)return;
            if(c.benchmarkReload&&!c.cleanRetry&&bridgeConfig&&bridgeConfig(rt,5,nullptr,nullptr,nullptr)==1){
                const int retry=bridgeConfig(rt,4,nullptr,nullptr,nullptr);
                if(retry==3)return;
                if(retry==6){respond(c,false,"Save or discard unsaved preset changes first");return;}
                if(retry==2||retry==7){
                    c.cleanRetry=true;c.reloadSeen=false;c.renderSeen=false;c.attemptedEnable=false;
                    c.warmup=now+std::chrono::seconds(3);c.deadline=now+std::chrono::seconds(60);
                    return;
                }
            }
            respond(c,false,state==5?"Reload compilation failed":!tech.handle?"Reload technique missing":
                !rt->get_technique_state(tech)?"Reload technique disabled":"Reload render unconfirmed");
            return;
        }
        if(c.action=="warmup_fps") {
            if(now>=c.warmup&&!s.overlay) {
                s.seconds=c.profileSeconds;start(s);s.fpsOnly=true;s.effectName="FPS_ONLY";
                s.status="Recording present-interval FPS...";c.action="profile";
            }
            return;
        }
        if(c.action=="warmup") {
            if(now>=c.warmup&&!s.overlay) {
                const auto tech=rt->find_technique(c.profileEffect.empty()?activeEffect(c):c.profileEffect.c_str(),
                    c.profileTechnique.empty()?activeTechnique(c):c.profileTechnique.c_str());
                if(!rt->get_effects_state()||!tech.handle||!rt->get_technique_state(tech)||
                   (!c.profileEffect.empty()&&c.profileGeneration!=c.reloadGeneration)||
                   (c.pair&&!verifyPair(rt,c))) {
                    respond(c,false,"Target effect not ready");return;
                }
                if(!c.profileEffect.empty()&&!profileSnapshot(rt,c.profileEffect,c.profileUniforms,c.profileTechniques)){
                    respond(c,false,"Profile state snapshot unavailable");return;
                }
                s.seconds=c.profileSeconds;start(s);c.action="profile";
            }
            return;
        }
        if(c.action=="profile"||c.action=="profile_phase") {
            if(!s.recording&&!s.draining) {
                s.seconds=c.originalSeconds;
                if(!c.profileEffect.empty()&&(c.profileGeneration!=c.reloadGeneration||!rt->get_effects_state()||!rt->get_technique_state(rt->find_technique(c.profileEffect.c_str(),c.profileTechnique.c_str()))||!verifyProfileSnapshot(rt,c)))respond(c,false,"Profile target changed during capture");
                else if(c.pair&&!verifyPair(rt,c))respond(c,false,"Comparison invalidated by reload or settings change");
                else if(s.status.rfind("Saved ",0)==0&&!s.output.empty())respond(c,true,s.output.u8string());
                else respond(c,false,"Profiler did not save valid logs");
            }
            return;
        }
    }
    // Commands are a small fixed grammar; no paths, scripts or shell execution.
    if(!pollDue)return;
    std::error_code ec;
    auto file=c.dir/L"command.txt";
    auto size=fs::file_size(file,ec);if(ec||size>4096)return;
    std::ifstream in(file);
    uint64_t seq=0;std::string op;
    if(!(in>>seq>>op)||seq<=c.last)return;
    c.last=seq;c.pending=seq;c.action=op;c.deadline=now+std::chrono::seconds(60);
    if(s.recording||s.draining){respond(c,false,"Profiler is busy");return;}
    if(op=="scope_begin"){
        std::string extra;
        if((in>>extra)||c.scoped||c.pair||c.pairPreparing||c.measurementActive||c.measurementPrepared||
           c.measurementIdleMode||!c.jobOriginal.empty()){
            respond(c,false,"Cannot begin job scope");return;
        }
        c.sessionOriginal.swap(c.original);c.sessionTechniques.swap(c.originalTechniques);
        c.sessionEffectsCaptured=c.originalEffectsCaptured;c.sessionEffectsState=c.originalEffectsState;
        c.originalEffectsCaptured=false;c.scoped=true;
        c.scopeExpected.clear();c.scopeTechniques.clear();c.scopeEffectsSet=false;c.scopeGeneration=c.reloadGeneration;
        respond(c,true,"Job scope opened");return;
    }
    if(op=="scope_verify"){
        std::string extra;
        const bool ok=!(in>>extra)&&verifyScope(rt,c);
        respond(c,ok,ok?"Job settings verified":"Job scope changed unexpectedly");return;
    }
    if(op=="scope_end"){
        std::string extra;
        if(in>>extra){respond(c,false,"Invalid ReShade control request");return;}
        const bool ok=endScope(rt,c);
        respond(c,ok,ok?"Job scope restored":"Job scope restoration not verified");return;
    }
    if(op=="pair_load"||op=="pair_load_preloaded") {
        if(bridgeCompilePreset&&bridgeCompilePreset(rt,8,nullptr,nullptr,0,nullptr,nullptr)!=1){respond(c,false,"Clear temporary preprocessor definitions before comparison");return;}
        const bool preloaded=op=="pair_load_preloaded";
        if(!pairTimestampAvailable){
            respond(c,false,"Install matching ReShade DLL with candidate timestamp support");return;
        }
        auto a=rt->find_technique(TargetEffect,TargetTechnique);
        bool skip=false,performance=false;
        reshade::get_config_value(rt,"GENERAL","SkipLoadingDisabledEffects",skip);
        reshade::get_config_value(rt,"GENERAL","PerformanceMode",performance);
        bool only=a.handle&&rt->get_technique_state(a)&&rt->get_effects_state();
        rt->enumerate_techniques(nullptr,[&](effect_runtime*,effect_technique h){
            if(rt->get_technique_state(h)&&h.handle!=a.handle)only=false;
        });
        if(skip){respond(c,false,"Pair requires SkipLoadingDisabledEffects disabled");return;}
        if(performance){respond(c,false,"Pair requires Performance Mode disabled");return;}
        if(!only){respond(c,false,"Pair requires only baseline X36 enabled");return;}
        if(preloaded&&!rt->find_technique(CandidateEffect,CandidateTechnique).handle){
            respond(c,false,"Preloaded candidate not found; inspect compiler diagnostics");return;
        }
        if(!inheritedPairDefinitions(rt)&&pairDefinitions(rt,TargetEffect)!=pairDefinitions(rt,CandidateEffect)){
            respond(c,false,"Pair compile definitions differ before reload");return;
        }
        if(!readPairUniforms(rt,TargetEffect,c.pairSettings)){
            respond(c,false,"Pair baseline schema unavailable");return;
        }
        c.pairMatrixOriginal.clear();
        c.variant='A';c.pairPreparing=true;c.pairInvalid=false;c.reloadSeen=preloaded;c.renderSeen=false;
        c.deadline=now+std::chrono::seconds(120);
        // Reuse preparation and confirm a fresh baseline render.
        c.action="pair_load";
        if(!preloaded)rt->reload_effect_next_frame(nullptr);
        return;
    }
    if(op=="pair_case"){
        // A matrix changes both already compiled variants together. Every
        // case starts from the original pair snapshot, not the previous case.
        if(!verifyPair(rt,c)||c.variant!='A'||s.overlay){
            respond(c,false,"Pair invalidated");return;
        }
        if(c.pairMatrixOriginal.empty())c.pairMatrixOriginal=c.pairSettings;
        PairUniforms desired=c.pairMatrixOriginal;
        std::string name;double value=0;
        std::map<std::string,bool> seen;
        while(in>>name){
            if(!(in>>value)){respond(c,false,"Missing numeric value");return;}
            auto it=desired.find(name);
            UniformValue next;
            if(it==desired.end()||!seen.emplace(name,true).second||
               !readUniform(rt,UniformKey{TargetEffect,name,0},next)||
               next.rows!=1||next.cols!=1||next.arrays!=0){
                respond(c,false,"ReShade uniform not found or not editable");return;
            }
            next.values={value};
            if(!normalizeUniform(next)){respond(c,false,"ReShade uniform type or shape mismatch");return;}
            it->second.value=next.values[0];
        }
        const PairUniforms previous=c.pairSettings;
        if(!applyPairUniforms(rt,TargetEffect,desired)||!applyPairUniforms(rt,CandidateEffect,desired)){
            const bool restoredA=applyPairUniforms(rt,TargetEffect,previous);
            const bool restoredB=applyPairUniforms(rt,CandidateEffect,previous);
            if(!restoredA||!restoredB)c.pairInvalid=true;
            respond(c,false,"Setting readback mismatch");return;
        }
        c.pairSettings=std::move(desired);
        const bool ok=verifyPair(rt,c);
        if(!ok)c.pairInvalid=true;
        respond(c,ok,ok?"Pair case settings applied and verified":"Pair invalidated");return;
    }
    if(op=="pair_window"){
        std::string variant,extra;int seconds=0,warm=0,reset=0;
        if(!(in>>variant>>seconds>>warm>>reset)||(in>>extra)||(variant!="A"&&variant!="B")||
           seconds<1||seconds>30||warm<0||warm>10000||(reset!=0&&reset!=1)||
           !verifyPair(rt,c)||!selectPair(rt,c,variant[0])){
            respond(c,false,"Invalid pair window or technique switch failed");return;
        }
        c.profileSeconds=seconds;c.pairWarmupMs=warm;c.pairReset=reset!=0;
        c.deadline=now+std::chrono::seconds(12);c.poll=now;return;
    }
    if(op=="pair_select"){
        std::string variant,extra;
        if(!(in>>variant)||(in>>extra)||(variant!="A"&&variant!="B")||!verifyPair(rt,c)||!selectPair(rt,c,variant[0])){
            respond(c,false,"Pair invalid or technique switch failed");return;
        }
        c.deadline=now+std::chrono::seconds(12);return;
    }
    if(op=="pair_verify"){
        const bool ok=verifyPair(rt,c);respond(c,ok,ok?"No reloads since priming; settings verified":"Pair invalidated");return;
    }
    if(op=="measurement_idle"){
        if(c.measurementPrepared||c.measurementActive||c.pair||c.pairPreparing||
           s.overlay||!allMeasurementTechniquesDisabled(rt)){
            respond(c,false,"Measurement idle requires all techniques disabled and overlay closed");return;
        }
        c.measurementIdleMode=true;
        c.measurementOriginalEffects=rt->get_effects_state();
        respond(c,true,"Measurement idle verified");return;
    }
    if(op=="measurement_prepare"){
        if(!c.measurementIdleMode||c.measurementPrepared||c.measurementActive||s.overlay||
           !allMeasurementTechniquesDisabled(rt)){
            respond(c,false,"Measurement idle requires all techniques disabled and overlay closed");return;
        }
        auto h=rt->find_technique(TargetEffect,TargetTechnique);
        c.measurementPrepared=true;
        s.baselineRendered=false;
        if(!rt->get_effects_state())rt->set_effects_state(true);
        rt->set_technique_state(h,true);
        // GPU resources may be created asynchronously. The controller polls
        // status for a fresh baseline render before applying job settings.
        respond(c,true,"Measurement shader activation requested");return;
    }
    if(op=="measurement_reload_idle"){
        if(!c.measurementIdleMode||c.measurementActive||c.measurementPrepared){
            respond(c,false,"Finish measurement before another operation");return;
        }
        c.reloadSeen=false;c.renderSeen=false;
        rt->reload_effect_next_frame(rt->find_technique(TargetEffect,TargetTechnique).handle?TargetEffect:nullptr);
        return;
    }
    if(op=="measurement_uniforms"){
        if(!c.measurementIdleMode||!c.measurementPrepared||c.measurementActive||s.overlay||
           !onlyMeasurementTarget(rt,false)||!s.baselineRendered){
            respond(c,false,"Measurement requires only X36 active, overlay closed and a rendered baseline");return;
        }
        std::ostringstream names;names<<"available";
        rt->enumerate_uniform_variables(TargetEffect,[&](effect_runtime*,effect_uniform_variable h){
            UniformValue v;char n[256]={};
            if(uniformInfo(rt,h,v)&&v.rows==1&&v.cols==1&&v.arrays==0){
                rt->get_uniform_variable_name(h,n);if(n[0])names<<' '<<n;
            }
        });
        respond(c,true,names.str());return;
    }
    if(op=="measurement_end"){
        const bool ok=endMeasurement(rt,c);
        respond(c,ok,ok?"Measurement target restored":"Measurement restoration failed");return;
    }
    if(op=="measurement_verify"){
        const bool ok=verifyMeasurement(rt,s);
        respond(c,ok,ok?"Measurement state verified":"Measurement state changed");return;
    }
    if(op=="measurement_begin"){
        std::string mode,extra;
        if(!(in>>mode)||(in>>extra)||(mode!="raw"&&mode!="shader")||!c.measurementIdleMode||c.measurementActive||
            c.pair||c.pairPreparing||s.overlay||
            (mode=="raw"?(c.measurementPrepared||!allMeasurementTechniquesDisabled(rt)):
                (!c.measurementPrepared||!onlyMeasurementTarget(rt,false)||!s.baselineRendered))){
            respond(c,false,"Measurement requires verified raw idle or freshly rendered X36");return;
        }
        c.measurementRaw=mode=="raw";
        if(!c.measurementRaw&&!readPairUniforms(rt,TargetEffect,c.measurementSettings)){
            respond(c,false,"Measurement settings snapshot unavailable");return;
        }
        c.measurementActive=true;c.measurementGeneration=c.reloadGeneration;
        if(!verifyMeasurement(rt,s)){
            endMeasurement(rt,c);
            respond(c,false,"Measurement state changed");return;
        }
        std::ostringstream snapshot;
        snapshot.imbue(std::locale::classic());
        snapshot<<std::setprecision(17)<<"verified";
        if(!c.measurementRaw){
            for(const auto& item:c.measurementSettings){
                if(!item.first.empty())
                    snapshot<<' '<<item.first<<'='<<item.second.value;
            }
        }
        respond(c,true,snapshot.str());return;
    }
    if(c.measurementActive){respond(c,false,"Finish measurement before another operation");return;}
    if(op=="preprocessor_list"||op=="preprocessor_set"||op=="preprocessor_clear"||op=="preset_get"||op=="preset_list"||op=="preset_load"||op=="preset_save"){
        if(!bridgeCompilePreset||!bridgeConfig){respond(c,false,"Matching runtime compile/preset ABI required");return;}
        if(c.scoped||c.pair||c.pairPreparing||c.measurementActive||c.measurementPrepared||c.measurementIdleMode||
           !c.original.empty()||!c.originalTechniques.empty()||c.originalEffectsCaptured||!c.jobOriginal.empty()){
            respond(c,false,"Restore temporary ReShade overrides before compile or preset operations");return;
        }
        const unsigned action=op=="preprocessor_list"?1:op=="preprocessor_set"?2:op=="preprocessor_clear"?3:
            op=="preset_get"?4:op=="preset_list"?5:op=="preset_load"?6:7;
        std::string target,encoded,extra;
        std::vector<std::string> values;std::vector<const char*> ptrs;
        if(action==1||action==2||action==6){
            if(!(in>>encoded)||!unhexName(encoded,target)){respond(c,false,"Invalid compile/preset request");return;}
        }
        if(action==2){
            unsigned count=0;
            if(!(in>>count)||count==0||count>64){respond(c,false,"Invalid compile/preset request");return;}
            for(unsigned i=0;i<count*2;++i){
                std::string value;
                if(!(in>>encoded)||!unhexName(encoded,value)){respond(c,false,"Invalid compile/preset request");return;}
                values.push_back(std::move(value));
            }
            for(const auto& v:values)ptrs.push_back(v.c_str());
        }
        if(in>>extra){respond(c,false,"Invalid compile/preset request");return;}
        char buffer[14000]={};size_t size=sizeof(buffer);
        if(action==6){
            if(bridgeCompilePreset(rt,4,nullptr,nullptr,0,buffer,&size)!=1||!size){respond(c,false,"Current preset unavailable");return;}
            c.compilePreviousPreset=buffer;c.compileRecoveryPreset=false;
        }
        size=sizeof(buffer);
        const int result=bridgeCompilePreset(rt,action,target.c_str(),ptrs.data(),ptrs.size(),buffer,&size);
        if(result==2){
            c.action=action==3?"compile_clear_wait":action==6?"preset_wait":"compile_wait";
            c.compileRecoveryPreset=false;c.deadline=now+std::chrono::seconds(120);return;
        }
        if(result==1){
            if(action==1||action==4||action==5){
                std::string message="compile_catalog";
                for(size_t i=0;i<size;){
                    const size_t n=std::strlen(buffer+i);
                    if(n>=size-i){respond(c,false,"Invalid compile/preset response");return;}
                    message+=" "+(n?hexName(std::string(buffer+i,n)):std::string("-"));
                    i+=n+1;
                }
                respond(c,true,message);return;
            }
            respond(c,true,action==7?"Preset saved":action==3?"Temporary definitions cleared":action==6?"Preset loaded":"Temporary definitions compiled");return;
        }
        respond(c,false,result==3?"ReShade runtime is busy":result==6?"Save or discard unsaved preset changes first":
            result==9?"Compile/preset catalog too large":result==10?"Clear temporary preprocessor definitions before preset changes":"Invalid compile/preset request");return;
    }
    if(op=="status") {
        auto tech=rt->find_technique(TargetEffect,TargetTechnique);
        std::string status=tech.handle?"technique_found":"technique_missing";
        status+=rt->get_effects_state()?" effects_enabled":" effects_disabled";
        if(tech.handle)status+=rt->get_technique_state(tech)?" technique_enabled":" technique_disabled";
        if(s.baselineRendered)status+=" baseline_rendered";
        if(inheritedPairDefinitions(rt))status+=" pair_inherit_v1";
        status+=" benchmark_reload_v2 scoped_controls_v1 pair_matrix_v1 precompiled_pair_v1 host_phase_v1 pair_diagnostics_v2 pair_window_v1 pair_preloaded_v1 job_settings_v1 colourspace_measure_v1 colourspace_idle_v2 colourspace_uniforms_v1 universal_controls_v1 effects_set_v1 fps_profile_v1";
        if(pairTimestampAvailable)status+=" pair_timestamps_v1";
        if(registerBridge)status+=" generic_profile_v1";
        status+=" uniform_metadata_v1";
        if(bridgeCompilePreset){status+=" compile_preset_v1";if(bridgeCompilePreset(rt,8,nullptr,nullptr,0,nullptr,nullptr)!=1)status+=" temporary_defines_active";}
        if(bridgeConfig){
            status+=" runtime_config_v1";
            if(bridgeConfig(rt,5,nullptr,nullptr,nullptr)==1)status+=" clean_reload_v1";
            if(bridgeConfigValues)status+=" generic_config_v1";
        }
        respond(c,true,status);return;
    }
    if(universalControl(rt,c,op,in))return;
    if(op=="reload"||op=="reload_benchmark") {
        c.benchmarkReload=op=="reload_benchmark";
        c.action="reload";c.variant='A';
        c.attemptedEnable=false;c.cleanRetry=false;
        const auto previous=rt->find_technique(TargetEffect,TargetTechnique);
        c.wasEnabled=previous.handle&&rt->get_technique_state(previous)&&rt->get_effects_state();
        if(c.benchmarkReload&&(!c.wasEnabled||c.scoped||!c.original.empty()||!c.originalTechniques.empty()||
           c.originalEffectsCaptured||c.pair||c.pairPreparing||c.measurementActive||
           (bridgeCompilePreset&&bridgeCompilePreset(rt,8,nullptr,nullptr,0,nullptr,nullptr)!=1))){
            respond(c,false,"Benchmark reload requires an active unmodified baseline");return;
        }
        // A missing technique can indicate a parser failure; full effect reload
        // lets ReShade rediscover it. No other effect files are changed.
        const bool found=rt->find_technique(TargetEffect,TargetTechnique).handle!=0;
        c.reloadSeen=false;c.renderSeen=false;
        rt->reload_effect_next_frame(found?TargetEffect:nullptr);return;
    }
    if(op=="restore") {
        const bool ok=restoreSettings(rt,c);respond(c,ok,ok?"Original settings restored":"Original settings not fully restored");return;
    }
    if(op=="restore_job"){
        const bool ok=restoreJobSettings(rt,c);
        respond(c,ok,ok?"Job settings restored":"Job settings not fully restored");return;
    }
    if(op=="set"||op=="set_job") {
        const bool scoped=op=="set_job";
        if(scoped&&!c.jobOriginal.empty()){respond(c,false,"Job settings already active");return;}
        std::string name;double value=0;
        UniformChanges changes,originals;
        while(in>>name) {
            if(!(in>>value)){respond(c,false,"Missing numeric value");return;}
            const UniformKey key{TargetEffect,name,0};
            UniformValue old;
            if(changes.count(key)||!readUniform(rt,key,old)||old.rows!=1||old.cols!=1||old.arrays!=0){
                respond(c,false,"ReShade uniform not found or not editable");return;
            }
            UniformValue next=old;next.values={value};
            if(!normalizeUniform(next)){respond(c,false,"ReShade uniform type or shape mismatch");return;}
            originals.emplace(key,old);changes.emplace(key,next);
        }
        if(changes.empty()){respond(c,false,"No settings");return;}
        if(scoped)c.jobOriginal=originals;
        else for(const auto& item:originals)c.original.emplace(item.first,item.second);
        for(const auto& item:changes){
            if(!writeUniform(rt,item.first,item.second)){
                restoreUniforms(rt,originals);
                respond(c,false,"Setting readback mismatch");return;
            }
        }
        if(c.scoped)for(const auto& item:changes)c.scopeExpected[item.first]=item.second;
        respond(c,true,"Settings applied and verified");return;
    }
    if(op=="profile_phase"){
        uint32_t epoch=0,warm=0,count=0;std::string extra;
        if(!(in>>epoch>>warm>>count)||(in>>extra)||!epoch||epoch>0x7fffffffu||warm>10000||!count||count>30000||
            !c.pair||!verifyPair(rt,c)||s.overlay){
            respond(c,false,"Invalid phase capture or pair not ready");return;
        }
        // Arm before acknowledging: the bridge then resets the host.
        // Capture runs by host frame range, not by this wall-clock deadline.
        s.seconds=0;start(s);s.phaseEpoch=epoch;s.phaseFirst=warm;s.phaseEnd=uint64_t(warm)+count;
        c.deadline=now+std::chrono::seconds(230);
        if(!reply(c.dir/(std::to_string(c.pending)+".armed"),"armed\n")){
            stop(s);respond(c,false,"Could not acknowledge phase arm");
        }
        return;
    }
    if(op=="profile_fps") {
        int seconds=0,warm=0;std::string extra;
        if(!(in>>seconds>>warm)||in>>extra||seconds<1||seconds>30||warm<0||warm>10000){
            respond(c,false,"Invalid capture duration or warmup");return;
        }
        c.profileSeconds=seconds;c.warmup=now+std::chrono::milliseconds(warm);
        c.action="warmup_fps";c.deadline=now+std::chrono::seconds(seconds+30);return;
    }
    if(op=="profile_target") {
        std::string e,t,extra;int seconds=0,warm=0;
        if(!registerBridge||c.pair||c.pairPreparing||c.measurementIdleMode||c.measurementPrepared||c.measurementActive||
           !(in>>e>>t>>seconds>>warm)||(in>>extra)||!unhexName(e,c.profileEffect)||!unhexName(t,c.profileTechnique)||
           seconds<1||seconds>30||warm<0||warm>10000){respond(c,false,"Invalid generic profile request");return;}
        const auto tech=rt->find_technique(c.profileEffect.c_str(),c.profileTechnique.c_str());
        if(!tech.handle||!rt->get_technique_state(tech)||!rt->get_effects_state()){
            respond(c,false,"Requested technique must be loaded and enabled");return;
        }
        c.profileGeneration=c.reloadGeneration;
        c.profileSeconds=seconds;c.warmup=now+std::chrono::milliseconds(warm);
        c.action="warmup";c.deadline=now+std::chrono::seconds(seconds+30);return;
    }
    if(op=="profile") {
        int seconds=0,warm=0;std::string extra;
        if(!(in>>seconds>>warm)||in>>extra||seconds<1||seconds>30||warm<0||warm>10000){
            respond(c,false,"Invalid capture duration or warmup");return;
        }
        auto tech=rt->find_technique(activeEffect(c),activeTechnique(c));
        if(!tech.handle||!rt->get_technique_state(tech)||!rt->get_effects_state()||(c.pair&&!verifyPair(rt,c))){
            respond(c,false,"Enable X36 effect first; comparison must remain valid");return;
        }
        c.profileSeconds=seconds;c.warmup=now+std::chrono::milliseconds(warm);
        c.action="warmup";c.deadline=now+std::chrono::seconds(seconds+30);return;
    }
    respond(c,false,"Unknown operation");
}
static void rendered(effect_runtime* rt,effect_technique tech,command_list*,resource_view,resource_view) {
    auto* s=rt->get_private_data<State>();
    if(!s)return;
    auto& c=s->control;
    if(!s->baselineRendered&&rt->find_technique(TargetEffect,TargetTechnique).handle==tech.handle)
        s->baselineRendered=true;
    if((c.action=="reload"||c.action=="shutdown_reload"||c.action=="pair_load")&&!c.reloadSeen)return;
    if(c.action=="reload"||c.action=="shutdown_reload"||c.action=="pair_load"||c.action=="pair_prime_b"||
       c.action=="pair_prime_a"||c.action=="pair_confirm_b"||c.action=="pair_confirm_a"||c.action=="pair_select"||c.action=="pair_window"){
        if(rt->find_technique(activeEffect(c),activeTechnique(c)).handle==tech.handle)c.renderSeen=true;
    }
}
static void init(effect_runtime* rt) {
    auto& s=*rt->create_private_data<State>();s.bridgeAvailable=registerBridge!=nullptr;
    reshade::get_config_value(rt,"X36Profiler","DurationSeconds",s.seconds);
    s.seconds=std::clamp(s.seconds,0,120);
    if(!s.bridgeAvailable)s.status="Measurement control available. GPU timing requires the matching profiler ReShade DLL.";
}
static void destroy(effect_runtime* rt) {
    auto* s=rt->get_private_data<State>();if(!s)return;
    try {releaseControl(rt,*s,false);if(s->recording||s->draining)save(rt,*s,"runtime destroyed");}catch(...){}
    rt->destroy_private_data<State>();
}
static void reload(effect_runtime* rt) {
    auto* s=rt->get_private_data<State>();if(!s)return;
    try {if(s->recording||s->draining)save(rt,*s,"effect reloaded");}catch(...){s->recording=s->draining=false;}
    s->target={};s->handles={};s->baselineRendered=false;
    ++s->control.reloadGeneration;
    if(s->control.pair&&!s->control.pairPreparing)s->control.pairInvalid=true;
    if(s->control.action=="reload"||s->control.action=="shutdown_reload"||s->control.action=="pair_load"||s->control.action=="measurement_reload_idle"){
        s->control.reloadSeen=true;
        s->control.renderSeen=false;
        s->control.warmup=Clock::now()+std::chrono::seconds(bridgeConfig?3:15);
    }
}
static bool overlay(effect_runtime* rt,bool open,input_source) {
    if(auto* s=rt->get_private_data<State>())s->overlay=open;
    return false;
}
static void present(effect_runtime* rt) {
    auto* s=rt->get_private_data<State>();if(!s)return;
    try {
        auto now=Clock::now();
        if(s->lastPresent.time_since_epoch().count())s->presentInterval=ms(now-s->lastPresent);
        s->lastPresent=now;
        if(s->recording&&s->fpsOnly){
            if(s->rows.size()>=MaxFrames)stop(*s);
            else if(s->presentInterval>0.0){
                Row row;
                row.frame=s->rows.size()+1;
                row.readFrame=row.frame;
                row.freq=10000000ull;
                row.count=0;
                row.ticks={1ull,1ull};
                row.marker=s->marker;
                row.elapsed=ms(now-s->start);
                row.presentInterval=s->presentInterval;
                row.overlayOpen=s->overlay;
                row.unixUs=std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::system_clock::now().time_since_epoch()).count();
                rt->get_screenshot_width_and_height(&row.w,&row.h);
                for(size_t i=0;i<SettingCount;++i)row.values[i]=std::numeric_limits<double>::quiet_NaN();
                row.status="ok";
                s->rows.push_back(std::move(row));
                s->submittedSincePresent=true;
            }
        }
        if(s->recording&&s->phaseEpoch){
            uint32_t epoch=0;uint64_t index=0;
            if(hostPhase(epoch,index)&&epoch==s->phaseEpoch){
                s->phaseSeen=true;
                if(index>=s->phaseEnd)stop(*s);
                else if(index>=s->phaseFirst&&!s->submittedSincePresent)++s->missingTechniqueFrames;
            }else if(s->phaseSeen)stop(*s);
        }else if(s->recording&&!s->submittedSincePresent)++s->missingTechniqueFrames;
        s->submittedSincePresent=false;
        controlTick(rt,*s,now);
        if(s->bridgeAvailable&&s->control.session.empty()&&!s->overlay&&rt->is_key_pressed(VK_F9)) {
            if(s->recording)stop(*s);
            else if(!s->draining)start(*s);
        }
        if(s->recording&&!s->overlay&&rt->is_key_pressed(VK_F8))++s->marker;
        if(s->recording&&s->seconds>0&&ms(now-s->start)>=s->seconds*1000.0)stop(*s);
        if(s->draining&&(s->pending.empty()||++s->drainFrames>=drainLimit(rt)))save(rt,*s,"capture ended");
    } catch(...) {s->recording=s->draining=false;s->status="Profiler error; capture stopped.";}
}
static void drawSettings(effect_runtime* rt) {
    auto* s=rt->get_private_data<State>();if(!s)return;
    ImGui::TextUnformatted("F9: start/stop | F8: mark an event in the CSV");
    ImGui::TextUnformatted("The existing ReShade GPU timestamp queries are recorded without extra GPU passes.");
    if(!s->recording&&!s->draining) {
        if(ImGui::SliderInt("Duration (0 = manual)",&s->seconds,0,120))
            reshade::set_config_value(rt,"X36Profiler","DurationSeconds",s->seconds);
        if(!s->control.session.empty())ImGui::TextUnformatted("Local bridge session active.");
        else if(s->bridgeAvailable&&ImGui::Button("Start capture"))start(*s);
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
        bridgeConfig=reinterpret_cast<BridgeConfigFn>(GetProcAddress(module,"ReShadeBridgeConfig"));
        bridgeConfigValues=reinterpret_cast<BridgeConfigValuesFn>(GetProcAddress(module,"ReShadeBridgeConfigValues"));
        bridgeCompilePreset=reinterpret_cast<BridgeCompilePresetFn>(GetProcAddress(module,"ReShadeBridgeCompilePreset"));
        registerBridge=reinterpret_cast<X36ProfileRegister>(GetProcAddress(module,"ReShadeProfilerSetCallback"));
        if(!registerBridge)
            registerBridge=reinterpret_cast<X36ProfileRegister>(GetProcAddress(module,"X36ProfilerSetCallback"));
        using PairVersion=unsigned(*)();
        auto version=reinterpret_cast<PairVersion>(GetProcAddress(module,"ReShadeProfilerVersion"));
        if(!version)
            version=reinterpret_cast<PairVersion>(GetProcAddress(module,"X36ProfilerPairVersion"));
        pairTimestampAvailable=version&&version()>=1;
        if(registerBridge)registerBridge(callback);
        reshade::register_event<reshade::addon_event::init_effect_runtime>(init);
        reshade::register_event<reshade::addon_event::destroy_effect_runtime>(destroy);
        reshade::register_event<reshade::addon_event::reshade_reloaded_effects>(reload);
        reshade::register_event<reshade::addon_event::reshade_present>(present);
        reshade::register_event<reshade::addon_event::reshade_render_technique>(rendered);
        reshade::register_event<reshade::addon_event::reshade_open_overlay>(overlay);
        reshade::register_overlay(nullptr,drawSettings);
    } else if(reason==DLL_PROCESS_DETACH) {
        if(registerBridge)registerBridge(nullptr);
        reshade::unregister_addon(mod);
    }
    return TRUE;
}
