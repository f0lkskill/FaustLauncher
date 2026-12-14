/* 开发用：验证 SmartP DLL 的 Snapshot v1 编码 / plan.v1 解析。
 * 不参与发布构建。 */
#include <cassert>
#include <cstdio>
#include <string>

#include "smartp_snapshot.h"
#include "smartp_wire.h"

int main() {
    smartp::Snapshot snap;
    snap.round = 7;
    snap.state.abnormality = true;
    smartp::Unit unit;
    unit.unit_id = 10212;
    unit.instance_id = 445566;
    unit.faction = 0;
    unit.hp = 120;
    unit.max_hp = 150;
    unit.mp = -15;
    unit.speed = 6;
    unit.offense_level = 40;
    unit.defense_level = 40;
    unit.can_act = true;
    unit.eroded = true;
    smartp::Buff buff;
    buff.keyword = "Charge";
    buff.stack = 3;
    buff.turn = 2;
    unit.buffs.push_back(buff);

    smartp::Slot slot;
    slot.slot_id = 1;
    slot.is_ally = false;
    slot.owner_instance_id = unit.instance_id;
    slot.owner_unit_id = unit.unit_id;
    slot.speed = 6;
    slot.owner_can_act = true;
    smartp::SkillEntry entry;
    entry.detail.id = 1021203;
    entry.detail.tier = 3;
    entry.detail.power = 4;
    entry.detail.def_type = 0;
    entry.detail.sin = "WRATH";
    entry.detail.coins.push_back({0, 4});
    entry.detail.coins.push_back({2, 6});
    entry.source = "current";
    entry.source_index = 2;
    entry.prescript_marked = true;
    slot.available.push_back(entry);
    slot.targets.push_back(3);
    snap.units.push_back(unit);
    snap.slots.push_back(slot);

    std::string payload = smartp::BuildPayloadJson(snap);
    std::printf("%s\n", payload.c_str());
    assert(payload.find("\"round\":7") != std::string::npos);
    assert(payload.find("\"encounterType\":\"AbnormalityFocused\"") !=
           std::string::npos);
    assert(payload.find("\"canAct\":true") != std::string::npos);
    assert(payload.find("\"keywords\":[\"EgoCorrosion\"]") !=
           std::string::npos);
    assert(payload.find("\"defType\":\"Attack\"") != std::string::npos);
    assert(payload.find("\"tags\":[\"PrescriptMarked\"]") !=
           std::string::npos);
    assert(payload.find("\"threatIndex\":{\"1\":[3]}") != std::string::npos);

    const char *plan =
        "{\"round\":7,\"native\":false,\"reason\":\"ok\",\"hits\":3,"
        "\"repairs\":1,\"demotions\":0,\"actions\":[{\"slot\":1,\"kind\":1,"
        "\"tier\":3,\"index\":0,\"skill\":1021203,\"target\":3,"
        "\"defense\":false,\"win\":0.75,\"l0\":0.5,\"dealt\":10.5,"
        "\"taken\":4,\"net\":6.5,\"rule\":\"core.clash_first\","
        "\"reason\":\"good\"}],\"metrics\":[1,1,1,0,0.5,0.5],\"notes\":[]}";
    smartp::Plan decoded;
    std::string err;
    bool ok = smartp::ParsePlanJson(plan, decoded, err);
    if (!ok) {
        std::fprintf(stderr, "parse failed: %s\n", err.c_str());
        return 1;
    }
    assert(decoded.round == 7);
    assert(decoded.actions.size() == 1);
    assert(decoded.actions[0].slot == 1);
    assert(decoded.actions[0].kind == 1);
    assert(decoded.actions[0].skill == 1021203);
    assert(decoded.actions[0].target == 3);
    assert(decoded.actions[0].win > 0.7);
    std::printf("wire test ok\n");
    return 0;
}
