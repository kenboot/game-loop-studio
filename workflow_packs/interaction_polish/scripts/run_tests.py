"""零额度自测：在 metadata.project_dir 中运行 metadata.test_command，退出码 0 为通过，否则把失败输出交给实现返修。"""
import argparse
import json
import os
import re
import subprocess
from pathlib import Path


def check(item):
    meta = item.get("metadata",{})
    command = meta.get("test_command")
    folder = item.get("reference_dir") or meta.get("project_dir")
    if not command:
        return {"verdict":"BLOCKED","summary":"未配置自测命令",
                "feedback":"请在工作项 metadata.test_command 填写测试命令，并在 metadata.project_dir 填写工程目录。"}
    if not isinstance(folder,str) or not folder.strip() or not Path(folder).is_dir():
        return {"verdict":"BLOCKED","summary":"工程目录不存在","feedback":f"metadata.project_dir 无效：{folder}"}
    log = Path(item["run_dir"])/"test-output.log"
    try:
        timeout = int(meta.get("test_timeout",900))
        if timeout <= 0:
            raise ValueError
    except (ValueError,TypeError,OverflowError):
        return {"verdict":"BLOCKED","summary":"自测时限无效","feedback":"请将 metadata.test_timeout 改为正整数秒。"}
    try:
        with log.open("wb") as out:
            proc = subprocess.run(command,cwd=folder,shell=True,stdin=subprocess.DEVNULL,stdout=out,stderr=subprocess.STDOUT,
                                  timeout=timeout,env={**os.environ,"PYTHONUTF8":"1"},
                                  creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    except subprocess.TimeoutExpired:
        return {"verdict":"REWORK","summary":f"自测超过 {timeout} 秒未结束","feedback":"测试可能卡死在等待输入或死循环，请检查。",
                "attachments":[str(log)]}
    text = log.read_bytes().decode("utf-8","replace")
    tail = "\n".join(text.strip().splitlines()[-40:])
    counts = re.findall(r"(\d+)\s+(passed|failed|errors?|通过|失败)",text,re.I)
    summary = "、".join(f"{n} {k}" for n,k in counts[-3:])
    if proc.returncode:
        return {"verdict":"REWORK","summary":f"自测失败（退出码 {proc.returncode}）"+(f"：{summary}" if summary else ""),
                "feedback":"失败输出末尾：\n"+tail[-1800:],"attachments":[str(log)]}
    return {"verdict":"PASS","summary":"自测通过"+(f"：{summary}" if summary else ""),"attachments":[str(log)]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--input",type=Path,required=True)
    parser.add_argument("--result-out",type=Path,required=True)
    args = parser.parse_args()
    args.result_out.write_text(json.dumps(check(json.loads(args.input.read_text("utf-8"))),ensure_ascii=False),"utf-8")
