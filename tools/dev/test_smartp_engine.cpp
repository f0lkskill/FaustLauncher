/* 开发用：验证 DLL 的引擎桥（临时文件 + 管道 + PLAN 解析）。 */
#include <cstdio>
#include <fstream>
#include <iterator>
#include <string>

#include "smartp_engine.h"

int main(int argc, char **argv) {
    if (argc < 3) {
        std::fprintf(stderr, "usage: %s payload.json SmartPEngine.exe [rules]\n",
                     argv[0]);
        return 2;
    }
    std::ifstream input(argv[1], std::ios::binary);
    std::string payload((std::istreambuf_iterator<char>(input)),
                        std::istreambuf_iterator<char>());
    std::wstring engine;
    for (const char *p = argv[2]; *p; ++p)
        engine.push_back((wchar_t)(unsigned char)*p);
    std::wstring rules;
    if (argc > 3)
        for (const char *p = argv[3]; *p; ++p)
            rules.push_back((wchar_t)(unsigned char)*p);
    smartp::EngineOutcome outcome =
        smartp::RunEngine(engine, rules, payload, 6.0, 8.0, 8000);
    if (!outcome.ok) {
        std::fprintf(stderr, "engine failed: %s\n", outcome.error.c_str());
        return 1;
    }
    std::printf("round=%d native=%d actions=%zu\n", outcome.plan.round,
                outcome.plan.native ? 1 : 0, outcome.plan.actions.size());
    for (const auto &action : outcome.plan.actions) {
        std::printf("slot=%d kind=%d index=%d skill=%d target=%d defense=%d\n",
                    action.slot, action.kind, action.index, action.skill,
                    action.target, action.defense ? 1 : 0);
    }
    return 0;
}
