import argparse
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input",type=Path,required=True)
    parser.add_argument("--result-out",type=Path,required=True)
    args = parser.parse_args()
    item = json.loads(args.input.read_text("utf-8"))
    if item["stage"]=="prepare":
        delivery = args.result_out.with_name("delivery.json")
        record = {"id":item["external_id"],"title":item["title"]}
        if item["metadata"].get("route")!="rework" or item["reworks"].get("check"):
            record["size"] = [128,128]
        delivery.write_text(json.dumps(record,ensure_ascii=False,indent=2),"utf-8")
        result = {"verdict":"PASS","summary":"交付清单已生成","attachments":[str(delivery)]}
    else:
        # stage_results holds the latest receipt of every upstream stage, so the check reads prepare's delivery directly.
        upstream = item.get("stage_results",{}).get("prepare") or item["previous_result"]
        delivery = next((Path(p) for p in upstream.get("attachments",[]) if Path(p).name=="delivery.json"),None)
        record = json.loads(delivery.read_text("utf-8")) if delivery and delivery.is_file() else {}
        missing = [key for key in ("id","title","size") if not record.get(key)]
        feedback = "请补充字段 "+", ".join(missing) if missing else ""
        evidence = args.result_out.with_name("checklist.md")
        evidence.write_text(f"# {item['title']}\n\n工作项 {item['external_id']}\n\n"
                            + (feedback if missing else "- [x] 标识、名称和尺寸齐全\n"),"utf-8")
        result = {"verdict":"REWORK" if missing else "PASS","summary":"交付清单缺项" if missing else "交付清单已核对",
                  "feedback":feedback,"attachments":[str(evidence)]}
    args.result_out.write_text(json.dumps(result,ensure_ascii=False),"utf-8")


if __name__ == "__main__":
    main()
