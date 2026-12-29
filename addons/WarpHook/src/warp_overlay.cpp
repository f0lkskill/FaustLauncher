/* warp_overlay.cpp —— 游戏内 Dear ImGui 外绘（声明式多分页）。
 *
 * 一个面板大小的通用窗口，顶部标题栏 + 分页卡承载各插件注册的分页：
 *   - WarpHook 默认不创建任何面板，只轮询共享内存里的 WARP_OVERLAY 声明区；
 *   - 外部插件写入 panels/rows 后由 DLL 渲染，最后一个分页固定为 WarpHook 设置；
 *   - 游戏启动后不直接弹面板，先显示项目图标与 F7 提示，随后隐藏等待 F7；
 *   - 窗口只覆盖面板本身，不做全屏透明，面板之外游戏照常接收鼠标；
 *   - 按住标题栏可拖动整个窗口，位置按相对游戏客户区的偏移保存；
 *   - 独立 D3D11 设备渲染，不 hook 游戏 D3D12 管线；失败只禁用外绘。
 */
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include <windows.h>
#include <d3d11.h>
#include <dxgi.h>
#include <wincodec.h>
#include <new>
#include <string>
#include <vector>
#include <cstdint>
#include <atomic>

#include "imgui.h"
#include "imgui_internal.h"
#include "backends/imgui_impl_win32.h"
#include "backends/imgui_impl_dx11.h"

#include "warp_layout.h"
#include "warp_overlay.h"

extern IMGUI_IMPL_API LRESULT ImGui_ImplWin32_WndProcHandler(
    HWND hWnd, UINT msg, WPARAM wParam, LPARAM lParam);
extern "C" WARP_HEADER *g_hdr;
extern "C" void warp_log(const char *msg, int value);
extern "C" HINSTANCE g_hinst;

namespace {

enum OverlayState { ST_OFF = 0, ST_WAIT = 1, ST_READY = 2, ST_DISABLED = 3 };
enum OverlayMode { MODE_HIDDEN = 0, MODE_WELCOME = 1, MODE_PANEL = 2 };

volatile LONG g_state = ST_OFF;
volatile LONG g_started = 0;
volatile LONG g_stop = 0;

HWND g_game = nullptr;
HWND g_overlay = nullptr;
ID3D11Device *g_dev = nullptr;
ID3D11DeviceContext *g_ctx = nullptr;
ID3D11Texture2D *g_target = nullptr;
ID3D11Texture2D *g_staging = nullptr;
ID3D11RenderTargetView *g_rtv = nullptr;
HDC g_screen_dc = nullptr;
HDC g_mem_dc = nullptr;
HBITMAP g_dib = nullptr;
void *g_dib_bits = nullptr;
bool g_imgui_ready = false;
// 外绘只允许一个线程处于 NewFrame..Render 之间；重入会直接把 ImGui
// 的帧状态踩坏，表现就是 g.WithinFrameScope 断言。
std::atomic_flag g_rendering = ATOMIC_FLAG_INIT;
bool g_f7_prev = false;
int g_win_x = 0;
int g_win_y = 0;
int g_win_w = 0;
int g_win_h = 0;

/* 通用窗口只覆盖面板本身，不做全屏透明。offset 相对游戏客户区左上角。 */
const int kTitleH = 30;
POINT g_offset = {40, 40};
bool g_offset_ready = false;
bool g_dragging = false;
POINT g_drag_start = {0, 0};
POINT g_drag_origin = {0, 0};

/* 面板默认不显示：游戏启动后先播放图标提示，之后由 F7 打开。 */
bool g_panel_visible = false;
bool g_show_welcome = true;
bool g_welcome_done = false;
ULONGLONG g_welcome_start = 0;
OverlayMode g_mode = MODE_HIDDEN;

ID3D11ShaderResourceView *g_logo = nullptr;
int g_logo_w = 0;
int g_logo_h = 0;

const int kWelcomW = 380;
const int kWelcomH = 108;

void log_overlay(const char *text) { warp_log(text, 0); }

WARP_OVERLAY *overlay_area() {
    if (!g_hdr) return nullptr;
    return reinterpret_cast<WARP_OVERLAY *>(
        reinterpret_cast<char *>(g_hdr) + WARP_OVERLAY_OFFSET);
}

std::wstring module_dir() {
    // 不能用固定文件名去找模块：DLL 从 1.0.1 起改成了 WarpHost_<version>.dll，
    // GetModuleHandleW(L"warp_host.dll") 会失败并退回游戏 exe 目录，字体路径
    // 就指到游戏目录去了。g_hinst 是 DllMain 拿到的本 DLL 模块句柄。
    HMODULE h = g_hinst;
    if (!h) h = GetModuleHandleW(nullptr);
    wchar_t buf[MAX_PATH];
    DWORD n = GetModuleFileNameW(h, buf, MAX_PATH);
    std::wstring s(buf, n ? n : 0);
    size_t p = s.find_last_of(L"\\/");
    return p == std::wstring::npos ? s : s.substr(0, p);
}

bool read_file_wide(const std::wstring &path, std::vector<BYTE> &out) {
    HANDLE h = CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ,
                           nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL,
                           nullptr);
    if (h == INVALID_HANDLE_VALUE) return false;
    LARGE_INTEGER size = {};
    if (!GetFileSizeEx(h, &size) || size.QuadPart <= 0 ||
        size.QuadPart > (LONGLONG)128 * 1024 * 1024) {
        CloseHandle(h);
        return false;
    }
    out.resize((size_t)size.QuadPart);
    size_t total = 0;
    while (total < out.size()) {
        DWORD want = (DWORD)((out.size() - total) > 0x100000
                                 ? 0x100000
                                 : (out.size() - total));
        DWORD got = 0;
        if (!ReadFile(h, out.data() + total, want, &got, nullptr) || got == 0) {
            CloseHandle(h);
            return false;
        }
        total += got;
    }
    CloseHandle(h);
    return true;
}

void load_default_font() {
    ImGuiIO &io = ImGui::GetIO();
    const std::wstring dir = module_dir();
    const std::wstring candidates[] = {
        dir + L"\\..\\..\\assets\\Font\\context\\ChineseFont.ttf",
        dir + L"\\..\\..\\assets\\Font\\Title\\ChineseFont.ttf",
        dir + L"\\assets\\Font\\context\\ChineseFont.ttf",
        dir + L"\\ChineseFont.ttf",
    };
    /* 不能直接用 AddFontFromFileTTF：字体缺失时它会走 IM_ASSERT_USER_ERROR
     * -> ErrorLog -> BeginErrorTooltip，而此时 ImGui 还没有可用字体/后端，
     * 错误提示反而会在 SetCurrentFont 里空指针崩溃。这里先用宽字符 API
     * 自己读文件；读不到就静默回退默认字体，不触发 ImGui 报错路径。 */
    for (const std::wstring &path : candidates) {
        std::vector<BYTE> data;
        if (!read_file_wide(path, data)) continue;
        ImFontConfig cfg;
        cfg.OversampleH = 2;
        cfg.OversampleV = 2;
        cfg.PixelSnapH = true;
        cfg.FontDataOwnedByAtlas = false; /* 让 atlas 自行拷贝，data 随后释放 */
        ImFont *f = io.Fonts->AddFontFromMemoryTTF(
            data.data(), (int)data.size(), 18.0f, &cfg,
            io.Fonts->GetGlyphRangesChineseFull());
        if (f) {
            io.FontDefault = f;
            log_overlay("外绘：已加载项目默认中文字体");
            return;
        }
    }
    io.Fonts->AddFontDefault();
    io.FontDefault = io.Fonts->Fonts[0];
    log_overlay("外绘：中文字体加载失败，回退默认字体");
}

/* 用 WIC 解码项目图标，转成 D3D11 纹理。失败只影响图标显示。 */
bool load_logo_texture() {
    std::wstring path = module_dir() + L"\\icon.png";
    if (GetFileAttributesW(path.c_str()) == INVALID_FILE_ATTRIBUTES)
        return false;

    HRESULT hr = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
    if (FAILED(hr) && hr != RPC_E_CHANGED_MODE) return false;

    IWICImagingFactory *factory = nullptr;
    hr = CoCreateInstance(CLSID_WICImagingFactory, nullptr,
                          CLSCTX_INPROC_SERVER, IID_PPV_ARGS(&factory));
    if (FAILED(hr) || !factory) return false;

    IWICBitmapDecoder *decoder = nullptr;
    IWICBitmapFrameDecode *frame = nullptr;
    IWICFormatConverter *conv = nullptr;
    bool ok = false;

    if (SUCCEEDED(factory->CreateDecoderFromFilename(
            path.c_str(), nullptr, GENERIC_READ,
            WICDecodeMetadataCacheOnLoad, &decoder)) &&
        SUCCEEDED(decoder->GetFrame(0, &frame)) &&
        SUCCEEDED(factory->CreateFormatConverter(&conv)) &&
        SUCCEEDED(conv->Initialize(frame, GUID_WICPixelFormat32bppRGBA,
                                   WICBitmapDitherTypeNone, nullptr, 0.0,
                                   WICBitmapPaletteTypeCustom))) {
        UINT w = 0, h = 0;
        if (SUCCEEDED(conv->GetSize(&w, &h)) && w > 0 && h > 0) {
            UINT stride = w * 4;
            UINT size = stride * h;
            std::vector<BYTE> pixels(size);
            if (SUCCEEDED(conv->CopyPixels(nullptr, stride, size,
                                           pixels.data()))) {
                D3D11_TEXTURE2D_DESC desc = {};
                desc.Width = w;
                desc.Height = h;
                desc.MipLevels = 1;
                desc.ArraySize = 1;
                desc.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
                desc.SampleDesc.Count = 1;
                desc.Usage = D3D11_USAGE_IMMUTABLE;
                desc.BindFlags = D3D11_BIND_SHADER_RESOURCE;
                D3D11_SUBRESOURCE_DATA data = {pixels.data(), stride, 0};
                ID3D11Texture2D *tex = nullptr;
                if (SUCCEEDED(g_dev->CreateTexture2D(&desc, &data, &tex)) &&
                    tex) {
                    D3D11_SHADER_RESOURCE_VIEW_DESC srvd = {};
                    srvd.Format = desc.Format;
                    srvd.ViewDimension = D3D11_SRV_DIMENSION_TEXTURE2D;
                    srvd.Texture2D.MipLevels = 1;
                    if (SUCCEEDED(g_dev->CreateShaderResourceView(
                            tex, &srvd, &g_logo))) {
                        g_logo_w = (int)w;
                        g_logo_h = (int)h;
                        ok = true;
                    }
                    tex->Release();
                }
            }
        }
    }

    if (conv) conv->Release();
    if (frame) frame->Release();
    if (decoder) decoder->Release();
    factory->Release();
    if (ok) log_overlay("外绘：已加载项目图标");
    return ok;
}

struct FindCtx { DWORD pid; HWND best; long area; };

BOOL CALLBACK find_enum(HWND h, LPARAM lp) {
    FindCtx *c = reinterpret_cast<FindCtx *>(lp);
    DWORD p = 0;
    GetWindowThreadProcessId(h, &p);
    if (p != c->pid) return TRUE;
    if (!IsWindowVisible(h)) return TRUE;
    RECT r;
    if (!GetWindowRect(h, &r)) return TRUE;
    long w = r.right - r.left;
    long hh = r.bottom - r.top;
    if (w < 320 || hh < 240) return TRUE;
    long area = w * hh;
    if (area > c->area) {
        c->area = area;
        c->best = h;
    }
    return TRUE;
}

bool find_game_window() {
    FindCtx c{GetCurrentProcessId(), nullptr, 0};
    EnumWindows(find_enum, reinterpret_cast<LPARAM>(&c));
    g_game = c.best;
    return g_game != nullptr;
}

LRESULT CALLBACK overlay_wndproc(HWND h, UINT msg, WPARAM wp, LPARAM lp) {
    switch (msg) {
    case WM_LBUTTONDOWN:
        /* 顶部标题栏区域用于拖动整个通用窗口，避免与面板内容抢点击。 */
        if (!g_dragging && (int)(short)HIWORD(lp) < kTitleH) {
            GetCursorPos(&g_drag_start);
            RECT wr;
            if (GetWindowRect(h, &wr)) {
                g_drag_origin.x = wr.left;
                g_drag_origin.y = wr.top;
                g_dragging = true;
                SetCapture(h);
                return 0;
            }
        }
        break;
    case WM_MOUSEMOVE:
        if (g_dragging) {
            POINT p;
            GetCursorPos(&p);
            int nx = g_drag_origin.x + (p.x - g_drag_start.x);
            int ny = g_drag_origin.y + (p.y - g_drag_start.y);
            SetWindowPos(h, HWND_TOPMOST, nx, ny, 0, 0,
                         SWP_NOSIZE | SWP_NOACTIVATE);
            if (g_game && IsWindow(g_game)) {
                POINT tl = {0, 0};
                ClientToScreen(g_game, &tl);
                g_offset.x = nx - tl.x;
                g_offset.y = ny - tl.y;
                g_offset_ready = true;
            }
            return 0;
        }
        break;
    case WM_LBUTTONUP:
        if (g_dragging) {
            g_dragging = false;
            ReleaseCapture();
            return 0;
        }
        break;
    case WM_CAPTURECHANGED:
        g_dragging = false;
        break;
    case WM_DESTROY:
        PostQuitMessage(0);
        return 0;
    default:
        break;
    }
    if (g_imgui_ready && ImGui_ImplWin32_WndProcHandler(h, msg, wp, lp))
        return 0;
    return DefWindowProcW(h, msg, wp, lp);
}

/* 欢迎卡片不需要交互，让鼠标完全穿透到游戏。 */
void set_click_through(bool on) {
    if (!g_overlay) return;
    LONG_PTR ex = GetWindowLongPtrW(g_overlay, GWL_EXSTYLE);
    LONG_PTR next = on ? (ex | WS_EX_TRANSPARENT)
                       : (ex & ~WS_EX_TRANSPARENT);
    if (next != ex) SetWindowLongPtrW(g_overlay, GWL_EXSTYLE, next);
}

bool create_overlay_window() {
    WNDCLASSEXW wc = {sizeof(wc)};
    wc.lpfnWndProc = overlay_wndproc;
    wc.hInstance = GetModuleHandleW(nullptr);
    wc.hCursor = LoadCursorW(nullptr, MAKEINTRESOURCEW(32512));
    wc.lpszClassName = L"WarpOverlayWindow";
    RegisterClassExW(&wc);

    g_overlay = CreateWindowExW(
        WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_NOACTIVATE,
        L"WarpOverlayWindow", L"WarpHook", WS_POPUP,
        0, 0, kWelcomW, kWelcomH, nullptr, nullptr, wc.hInstance, nullptr);
    if (!g_overlay) return false;
    return true;
}

/* 离屏纹理 + 读回，不经 DXGI Present：ReShade 之类的 Present hook 抓不到。 */
bool create_target(int w, int h) {
    if (g_rtv) { g_rtv->Release(); g_rtv = nullptr; }
    if (g_staging) { g_staging->Release(); g_staging = nullptr; }
    if (g_target) { g_target->Release(); g_target = nullptr; }

    D3D11_TEXTURE2D_DESC td = {};
    td.Width = (UINT)w;
    td.Height = (UINT)h;
    td.MipLevels = 1;
    td.ArraySize = 1;
    td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    td.SampleDesc.Count = 1;
    td.Usage = D3D11_USAGE_DEFAULT;
    td.BindFlags = D3D11_BIND_RENDER_TARGET;
    if (FAILED(g_dev->CreateTexture2D(&td, nullptr, &g_target)) || !g_target)
        return false;
    if (FAILED(g_dev->CreateRenderTargetView(g_target, nullptr, &g_rtv)) ||
        !g_rtv)
        return false;

    D3D11_TEXTURE2D_DESC sd = td;
    sd.Usage = D3D11_USAGE_STAGING;
    sd.BindFlags = 0;
    sd.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
    if (FAILED(g_dev->CreateTexture2D(&sd, nullptr, &g_staging)) ||
        !g_staging)
        return false;

    if (g_dib) {
        DeleteObject(g_dib);
        g_dib = nullptr;
        g_dib_bits = nullptr;
    }
    BITMAPINFO bmi = {};
    bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    bmi.bmiHeader.biWidth = w;
    bmi.bmiHeader.biHeight = -h;   /* 自上而下 */
    bmi.bmiHeader.biPlanes = 1;
    bmi.bmiHeader.biBitCount = 32;
    bmi.bmiHeader.biCompression = BI_RGB;
    g_dib = CreateDIBSection(g_mem_dc, &bmi, DIB_RGB_COLORS, &g_dib_bits,
                             nullptr, 0);
    if (!g_dib || !g_dib_bits) return false;
    SelectObject(g_mem_dc, g_dib);
    return true;
}

bool create_device(int w, int h) {
    D3D_FEATURE_LEVEL fl;
    HRESULT hr = D3D11CreateDevice(
        nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr,
        D3D11_CREATE_DEVICE_BGRA_SUPPORT, nullptr, 0,
        D3D11_SDK_VERSION, &g_dev, &fl, &g_ctx);
    if (FAILED(hr) || !g_dev || !g_ctx) return false;

    g_screen_dc = GetDC(nullptr);
    if (!g_screen_dc) return false;
    g_mem_dc = CreateCompatibleDC(g_screen_dc);
    if (!g_mem_dc) return false;

    g_win_w = w;
    g_win_h = h;
    return create_target(w, h);
}

void resize(int w, int h) {
    if (w <= 0 || h <= 0) return;
    if (!create_target(w, h)) return;
    g_win_w = w;
    g_win_h = h;
}

void emit_event(int panel, int row, int kind, int value) {
    WARP_OVERLAY *ov = overlay_area();
    if (!ov) return;
    ov->event_panel = panel;
    ov->event_row = row;
    ov->event_kind = kind;
    ov->event_value = value;
    ov->event_seq = ov->event_seq + 1;
}

void render_rows(WARP_OVERLAY *ov, WARP_OVERLAY_PANEL *p) {
    int first = p->row_first;
    int count = p->row_count;
    for (int j = 0; j < count; ++j) {
        int idx = first + j;
        if (idx < 0 || idx >= WARP_OVERLAY_MAX_ROWS) break;
        WARP_OVERLAY_ROW *r = &ov->rows[idx];
        char text[WARP_OVERLAY_TEXT_LEN];
        memcpy(text, r->text, WARP_OVERLAY_TEXT_LEN - 1);
        text[WARP_OVERLAY_TEXT_LEN - 1] = '\0';
        switch (r->kind) {
        case WARP_OVERLAY_ROW_TEXT:
            ImGui::TextWrapped("%s", text);
            break;
        case WARP_OVERLAY_ROW_LABEL:
            ImGui::PushStyleColor(ImGuiCol_Text,
                                  ImGui::GetStyleColorVec4(ImGuiCol_TextDisabled));
            ImGui::TextWrapped("%s", text);
            ImGui::PopStyleColor();
            break;
        case WARP_OVERLAY_ROW_SEP:
            ImGui::Separator();
            break;
        case WARP_OVERLAY_ROW_CHECK: {
            bool v = r->ival != 0;
            if (ImGui::Checkbox(text, &v)) {
                r->ival = v ? 1 : 0;
                emit_event(p->id, r->id, 0, r->ival);
            }
            break;
        }
        case WARP_OVERLAY_ROW_BUTTON:
            if (ImGui::Button(text)) emit_event(p->id, r->id, 1, 0);
            break;
        default:
            ImGui::TextWrapped("%s", text);
            break;
        }
    }
}

/* WarpHook 自己的设置分页，固定排在所有插件分页之后且始终存在。 */
void render_settings_tab() {
    ImGui::Text("版本：%s", WARP_HOOK_VERSION_TEXT);
    ImGui::Text("协议：v%d", WARP_VERSION);
    ImGui::Text("渲染后端：D3D11 独立窗口");
    ImGui::Separator();
    if (ImGui::Checkbox("游戏启动时显示图标提示", &g_show_welcome)) {
        if (!g_show_welcome) {
            g_welcome_done = true;
            g_welcome_start = 0;
        } else {
            g_welcome_done = false;
            g_welcome_start = 0;
        }
    }
    ImGui::TextDisabled("关闭后启动游戏只显示图标，不弹出提示卡片。");
    ImGui::Separator();
    ImGui::TextDisabled("F7：显示/隐藏工具箱；按住标题栏可拖动。");
}

void draw_title_bar() {
    ImDrawList *dl = ImGui::GetWindowDrawList();
    ImVec2 p = ImGui::GetWindowPos();
    float w = ImGui::GetWindowWidth();
    float fs = ImGui::GetFontSize();
    float th = (float)kTitleH;
    dl->AddRectFilled(p, ImVec2(p.x + w, p.y + th),
                      ImGui::GetColorU32(ImGuiCol_TitleBgActive));
    dl->AddLine(ImVec2(p.x, p.y + th), ImVec2(p.x + w, p.y + th),
                ImGui::GetColorU32(ImGuiCol_Separator), 1.0f);
    dl->AddText(ImVec2(p.x + 10.0f, p.y + (th - fs) * 0.5f),
                ImGui::GetColorU32(ImGuiCol_Text),
                "WarpHook(" WARP_HOOK_VERSION_TEXT ")");
    const char *hint = "F7 开关";
    ImVec2 ts = ImGui::CalcTextSize(hint);
    dl->AddText(ImVec2(p.x + w - ts.x - 12.0f, p.y + (th - ts.y) * 0.5f),
                IM_COL32(205, 208, 214, 235), hint);
}

/* 单个通用窗口 + 顶部分页卡：每个 panel 就是一个插件注册的分页。 */
void draw_panels() {
    WARP_OVERLAY *ov = overlay_area();
    if (!ov) return;
    int n = ov->panel_count;
    if (n < 0) n = 0;
    if (n > WARP_OVERLAY_MAX_PANELS) n = WARP_OVERLAY_MAX_PANELS;
    ImGuiIO &io = ImGui::GetIO();
    ImGui::SetNextWindowPos(ImVec2(0, 0), ImGuiCond_Always);
    ImGui::SetNextWindowSize(io.DisplaySize, ImGuiCond_Always);
    if (!ImGui::Begin("WarpHook", nullptr,
                      ImGuiWindowFlags_NoTitleBar |
                      ImGuiWindowFlags_NoCollapse |
                      ImGuiWindowFlags_NoMove |
                      ImGuiWindowFlags_NoResize |
                      ImGuiWindowFlags_NoSavedSettings)) {
        ImGui::End();
        return;
    }
    draw_title_bar();
    ImGui::SetCursorPos(ImVec2(8.0f, (float)kTitleH + 6.0f));
    if (ImGui::BeginTabBar("##084tabs")) {
        bool any_plugin_tab = false;
        for (int i = 0; i < n; ++i) {
            WARP_OVERLAY_PANEL *p = &ov->panels[i];
            if (!p->id || !p->visible) continue;
            char title[WARP_OVERLAY_TITLE_LEN];
            memcpy(title, p->title, WARP_OVERLAY_TITLE_LEN - 1);
            title[WARP_OVERLAY_TITLE_LEN - 1] = '\0';
            if (ImGui::BeginTabItem(title)) {
                render_rows(ov, p);
                ImGui::EndTabItem();
            }
            any_plugin_tab = true;
        }
        /* 没有插件分页时内置设置是唯一分页，显式选中它。 */
        ImGuiTabItemFlags settings_flags =
            any_plugin_tab ? 0 : ImGuiTabItemFlags_SetSelected;
        if (ImGui::BeginTabItem("WarpHook 设置", nullptr, settings_flags)) {
            render_settings_tab();
            ImGui::EndTabItem();
        }
        ImGui::EndTabBar();
    }
    ImGui::End();
}

/* 欢迎卡片：图标 + F7 提示，透明度与位置由启动时间驱动。 */
void draw_welcome(float alpha) {
    ImGuiIO &io = ImGui::GetIO();
    const float a = alpha < 0.0f ? 0.0f : (alpha > 1.0f ? 1.0f : alpha);
    ImGui::SetNextWindowPos(ImVec2(0, 0), ImGuiCond_Always);
    ImGui::SetNextWindowSize(io.DisplaySize, ImGuiCond_Always);
    ImGui::PushStyleColor(ImGuiCol_WindowBg,
                          ImVec4(0.055f, 0.062f, 0.078f, a));
    ImGui::Begin("##warp_welcome", nullptr,
                 ImGuiWindowFlags_NoTitleBar |
                 ImGuiWindowFlags_NoResize |
                 ImGuiWindowFlags_NoMove |
                 ImGuiWindowFlags_NoSavedSettings |
                 ImGuiWindowFlags_NoScrollbar |
                 ImGuiWindowFlags_NoScrollWithMouse |
                 ImGuiWindowFlags_NoNav);
    if (g_logo) {
        ImGui::SetCursorPos(ImVec2(20.0f, 18.0f));
        ImGui::Image((ImTextureID)(intptr_t)g_logo, ImVec2(72.0f, 72.0f),
                     ImVec2(0, 0), ImVec2(1, 1),
                     ImVec4(1, 1, 1, a), ImVec4(0, 0, 0, 0));
    }
    ImGui::SetCursorPos(ImVec2(g_logo ? 110.0f : 24.0f, 26.0f));
    ImGui::TextColored(ImVec4(0.96f, 0.96f, 0.98f, a), "WarpHook");
    ImGui::SetCursorPos(ImVec2(g_logo ? 110.0f : 24.0f, 54.0f));
    ImGui::TextColored(ImVec4(0.72f, 0.75f, 0.80f, a),
                       "按 F7 开关工具箱");
    ImGui::End();
    ImGui::PopStyleColor();
}

/* 把渲染结果读回 BGRA 并交给 GDI 分层窗口，完全绕开 DXGI Present。 */
void present_layered() {
    if (!g_staging || !g_target || !g_dib_bits) return;
    g_ctx->CopyResource(g_staging, g_target);
    D3D11_MAPPED_SUBRESOURCE m = {};
    if (FAILED(g_ctx->Map(g_staging, 0, D3D11_MAP_READ, 0, &m))) return;
    const int w = g_win_w;
    const int h = g_win_h;
    for (int y = 0; y < h; ++y) {
        const uint32_t *src = reinterpret_cast<const uint32_t *>(
            reinterpret_cast<const BYTE *>(m.pData) + (size_t)y * m.RowPitch);
        uint32_t *dst = reinterpret_cast<uint32_t *>(
            reinterpret_cast<BYTE *>(g_dib_bits) + (size_t)y * w * 4);
        for (int x = 0; x < w; ++x) {
            uint32_t p = src[x];
            uint32_t a = p >> 24;
            if (a == 0) {
                dst[x] = 0;
            } else if (a == 255) {
                dst[x] = p;
            } else {
                uint32_t r = (p >> 16) & 0xff;
                uint32_t g = (p >> 8) & 0xff;
                uint32_t b = p & 0xff;
                r = (r * a + 127) / 255;
                g = (g * a + 127) / 255;
                b = (b * a + 127) / 255;
                dst[x] = (a << 24) | (r << 16) | (g << 8) | b;
            }
        }
    }
    g_ctx->Unmap(g_staging, 0);

    POINT dst = {g_win_x, g_win_y};
    SIZE sz = {w, h};
    POINT src = {0, 0};
    BLENDFUNCTION bf = {AC_SRC_OVER, 0, 255, AC_SRC_ALPHA};
    if (!UpdateLayeredWindow(g_overlay, g_screen_dc, &dst, &sz, g_mem_dc,
                             &src, 0, &bf, ULW_ALPHA)) {
        static bool logged = false;
        if (!logged) {
            logged = true;
            warp_log("外绘：UpdateLayeredWindow 失败", (int)GetLastError());
        }
    }
}

void render(float alpha, bool welcome) {
    if (!g_imgui_ready || !g_rtv) return;
    if (g_rendering.test_and_set(std::memory_order_acquire)) return;
    ImGuiContext *ctx = ImGui::GetCurrentContext();
    if (!ctx) {
        g_rendering.clear(std::memory_order_release);
        return;
    }
    // 上一次渲染若因异常路径停在帧内，先结束旧帧再开新帧；正常路径这里
    // WithinFrameScope 已经是 false。
    if (ctx->WithinFrameScope) ImGui::EndFrame();
    ImGui_ImplDX11_NewFrame();
    ImGui_ImplWin32_NewFrame();
    ImGui::GetIO().DisplaySize = ImVec2((float)g_win_w, (float)g_win_h);
    ImGui::NewFrame();
    if (welcome) {
        draw_welcome(alpha);
    } else {
        draw_panels();
    }
    ImGui::Render();

    float clear[4] = {0.0f, 0.0f, 0.0f, 0.0f};
    g_ctx->OMSetRenderTargets(1, &g_rtv, nullptr);
    g_ctx->ClearRenderTargetView(g_rtv, clear);
    ImGui_ImplDX11_RenderDrawData(ImGui::GetDrawData());
    present_layered();
    g_rendering.clear(std::memory_order_release);
}

float welcome_alpha(ULONGLONG now) {
    if (!g_welcome_start) return 0.0f;
    double t = (double)(now - g_welcome_start) / 1000.0;
    const double fade_in = 0.8;
    const double hold = 8.0;
    const double fade_out = 1.5;
    if (t <= 0.0) return 0.0f;
    if (t < fade_in) return (float)(t / fade_in);
    if (t < hold) return 1.0f;
    if (t < hold + fade_out)
        return (float)(1.0 - (t - hold) / fade_out);
    return 0.0f;
}

bool welcome_finished(ULONGLONG now) {
    if (!g_welcome_start) return false;
    return (double)(now - g_welcome_start) / 1000.0 >= 10.5;
}

void sync_window(bool welcome) {
    if (!g_game || !IsWindow(g_game)) return;
    POINT tl = {0, 0};
    ClientToScreen(g_game, &tl);
    int x, y, w, h;
    if (welcome) {
        RECT cr;
        GetClientRect(g_game, &cr);
        w = kWelcomW;
        h = kWelcomH;
        double t = (double)(GetTickCount64() - g_welcome_start) / 1000.0;
        double slide = t < 0.8 ? (1.0 - t / 0.8) * 60.0 : 0.0;
        x = tl.x + (cr.right - cr.left) - w - 24 + (int)slide;
        y = tl.y + 24;
    } else {
        WARP_OVERLAY *ov = overlay_area();
        if (!ov) return;
        int n = ov->panel_count;
        if (n < 0) n = 0;
        if (n > WARP_OVERLAY_MAX_PANELS) n = WARP_OVERLAY_MAX_PANELS;
        int px = 40, py = 40;
        w = 440;
        h = 600;
        for (int i = 0; i < n; ++i) {
            WARP_OVERLAY_PANEL *p = &ov->panels[i];
            if (!p->id || !p->visible) continue;
            px = p->x;
            py = p->y;
            w = p->w;
            h = p->h;
            break;
        }
        /* 没有任何插件分页时仍显示内置 WarpHook 设置页，使用默认尺寸。 */
        if (w < 280) w = 280;
        if (h < 200) h = 200;
        if (!g_offset_ready) {
            g_offset.x = px;
            g_offset.y = py;
            g_offset_ready = true;
        }
        x = tl.x + g_offset.x;
        y = tl.y + g_offset.y;
    }
    if (w != g_win_w || h != g_win_h) resize(w, h);
    g_win_x = x;
    g_win_y = y;
}

bool game_foreground() {
    HWND fg = GetForegroundWindow();
    DWORD pid = 0;
    if (fg) GetWindowThreadProcessId(fg, &pid);
    return pid == GetCurrentProcessId();
}

bool has_panels() {
    WARP_OVERLAY *ov = overlay_area();
    if (!ov) return false;
    /* 内置 WarpHook 设置分页始终存在，声明区可用即可呼出工具箱。 */
    return true;
}

bool init_overlay() {
    if (!create_overlay_window()) return false;
    if (!create_device(kWelcomW, kWelcomH)) return false;

    IMGUI_CHECKVERSION();
    ImGui::CreateContext();
    ImGuiIO &io = ImGui::GetIO();
    io.ConfigFlags |= ImGuiConfigFlags_NavEnableKeyboard;
    io.IniFilename = nullptr;
    /* 初始化完成前关闭错误提示气泡：此时字体/渲染后端尚未就绪，
     * 任何 IM_ASSERT_USER_ERROR 进入 BeginErrorTooltip 都可能崩溃。 */
    io.ConfigErrorRecoveryEnableTooltip = false;
    ImGui::StyleColorsDark();
    ImGuiStyle &style = ImGui::GetStyle();
    style.WindowRounding = 8.0f;
    style.FrameRounding = 4.0f;

    // 字体必须在 D3D11 后端 Init 之前装好：后端 Init 会一次性构建字体
    // 纹理。先 Init 再 AddFontFromFileTTF，io.FontDefault 指向的字体没有
    // 对应纹理，渲染时可能访问空字体指针。1.0.2 的崩溃点就在 ImGui 内部
    // 读字体大小的指令上。
    load_default_font();
    if (!ImGui_ImplWin32_Init(g_overlay)) return false;
    if (!ImGui_ImplDX11_Init(g_dev, g_ctx)) return false;
    load_logo_texture();

    io.ConfigErrorRecoveryEnableTooltip = true;
    g_imgui_ready = true;
    g_state = ST_READY;
    log_overlay("外绘：声明式多分页已就绪");
    return true;
}

void disable_overlay() {
    g_state = ST_DISABLED;
    g_imgui_ready = false;
    log_overlay("外绘：初始化失败，已禁用外绘");
}

DWORD WINAPI overlay_thread(LPVOID) {
    for (int i = 0; i < 600 && !g_stop; ++i) {
        if (g_hdr && find_game_window()) break;
        Sleep(100);
    }
    if (!g_game) {
        disable_overlay();
        return 0;
    }
    g_state = ST_WAIT;
    if (!init_overlay()) {
        disable_overlay();
        return 0;
    }

    bool shown = false;
    while (!g_stop) {
        bool f7 = (GetAsyncKeyState(VK_F7) & 0x8000) != 0;
        if (f7 && !g_f7_prev) {
            g_panel_visible = !g_panel_visible;
            if (g_panel_visible) {
                g_welcome_done = true;
                g_welcome_start = 0;
            }
        }
        g_f7_prev = f7;

        MSG msg;
        while (PeekMessageW(&msg, nullptr, 0, 0, PM_REMOVE)) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }

        ULONGLONG now = GetTickCount64();
        /* 欢迎提示从游戏首次进入前台开始计时，避免加载阶段把 10 秒耗光。 */
        if (!g_welcome_done && g_show_welcome && !g_panel_visible &&
            !g_welcome_start && game_foreground()) {
            g_welcome_start = now;
        }
        if (!g_welcome_done && g_welcome_start && welcome_finished(now))
            g_welcome_done = true;
        bool welcome = g_show_welcome && !g_welcome_done && g_welcome_start &&
                       !welcome_finished(now) && game_foreground();
        bool panel = g_panel_visible && has_panels() && game_foreground();
        OverlayMode want_mode = panel ? MODE_PANEL
                             : welcome ? MODE_WELCOME
                                       : MODE_HIDDEN;

        if (want_mode != MODE_HIDDEN) {
            if (want_mode != g_mode) {
                set_click_through(want_mode == MODE_WELCOME);
                g_mode = want_mode;
                log_overlay(want_mode == MODE_WELCOME
                                ? "外绘：显示启动提示"
                                : "外绘：显示工具箱面板");
            }
            sync_window(want_mode == MODE_WELCOME);
            render(welcome_alpha(now), want_mode == MODE_WELCOME);
            if (!shown) { ShowWindow(g_overlay, SW_SHOWNA); shown = true; }
        } else if (shown) {
            ShowWindow(g_overlay, SW_HIDE);
            shown = false;
            g_mode = MODE_HIDDEN;
            log_overlay("外绘：隐藏外绘窗口");
        }
        Sleep(16);
    }

    if (g_overlay) DestroyWindow(g_overlay);
    g_overlay = nullptr;
    return 0;
}

}  // namespace

extern "C" void warp_overlay_start(void) {
    if (InterlockedCompareExchange(&g_started, 1, 0) != 0)
        return;
    HANDLE t = CreateThread(nullptr, 0, overlay_thread, nullptr, 0, nullptr);
    if (t) CloseHandle(t);
}

extern "C" void warp_overlay_stop(void) {
    g_stop = 1;
}

extern "C" int warp_overlay_state(void) {
    return (int)g_state;
}
