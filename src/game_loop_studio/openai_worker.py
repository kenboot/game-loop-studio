"""The bundled ChatGPT API adapter's stdin/stdout client for OpenAI Responses."""
import argparse
import base64
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


ENDPOINT = "https://api.openai.com/v1/responses"
DEFAULT_MODEL = "gpt-6.2-sol"
INSTRUCTIONS = (
    "按工单完成文本规划或只读文字复核。以工单内提供的文字为依据；你无法打开本地路径、运行命令或生成文件。"
    "如果复核必须检查未提供的文件、图片、音视频或实机结果，返回 BLOCKED 并说明缺失的证据。"
    "回件的 attachments 填 []，metrics 填 {}。"
)
SHELL_TOOL = {"type":"shell","environment":{"type":"local"}}
WINDOWS_COMMAND_LIMIT = 24_000  # UTF-16 units; leave room for the sandbox launcher.


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ReceiptError(ValueError):
    pass


def ask(key, model, prompt, schema, effort="", *, shell=False):
    payload = {
        "model":model,"input":prompt,"instructions":INSTRUCTIONS,"store":False,
        "text":{"format":{"type":"json_schema","name":"studio_verdict","schema":schema,"strict":True}},
    }
    if shell:
        payload["tools"] = [SHELL_TOOL]
        language = "Windows PowerShell" if os.name=="nt" else "POSIX sh"
        payload["instructions"] = (f"用工作台提供的本地 {language} 执行工单。命令必须可无人值守运行。"
                                   "操作范围以工单和沙箱许可为准。回件只在最终回复中返回，附件填实际交付物的路径，metrics 填 {}。")
    if effort:
        payload["reasoning"] = {"effort":effort}
    request = Request(ENDPOINT,data=json.dumps(payload,ensure_ascii=False).encode("utf-8"),
                      headers={"Authorization":f"Bearer {key}","Content-Type":"application/json"})
    with build_opener(NoRedirect()).open(request,timeout=120) as response:
        return json.load(response)


def receipt(response, *, shell=False):
    if response.get("status")!="completed":
        raise ReceiptError("OpenAI API 未返回完整回件，请检查模型和工单长度")
    content = [part for item in response.get("output",[]) if item.get("type")=="message" and item.get("role")=="assistant"
               for part in item.get("content",[])]
    if any(part.get("type")=="refusal" for part in content):
        raise ReceiptError("OpenAI API 拒绝处理本次工单")
    try:
        result = json.loads("".join(part["text"] for part in content if part.get("type")=="output_text"))
    except ValueError as exc:
        raise ReceiptError("OpenAI API 没有返回有效的 JSON 回件") from exc
    if not isinstance(result,dict) or not isinstance(result.get("attachments"),list):
        raise ReceiptError("OpenAI API 回件格式不符")
    if not shell and result["attachments"]:
        raise ReceiptError("文本回件的 attachments 必须为空列表")
    return result


def tool_env(home):
    desktop = {"CODEX_APP_RUNTIME_CLI_PATH","CODEX_APP_TOOLS_PIPE_PATH","CODEX_WINDOWS_REGISTERED_CORE",
               "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY","CODEX_SQLITE_HOME"}
    env = {k:v for k,v in os.environ.items() if k.upper() not in desktop
           and not any(secret in k.upper() for secret in ("KEY","TOKEN","SECRET","PASSWORD","CREDENTIAL"))}
    env["CODEX_HOME"] = home
    return env


def run_shell(spec, command, timeout, limit):
    if not isinstance(command,str) or not command.strip():
        raise ReceiptError("模型返回了无效的本地命令")
    script_input = None
    cwd = spec.get("cwd")
    if os.name=="nt":
        shell = str(Path(os.environ["SystemRoot"])/"System32/WindowsPowerShell/v1.0/powershell.exe")
        # Use EncodedCommand to preserve PowerShell quoting through the Windows sandbox launcher.
        preamble = "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
        if cwd:
            # Windows can launch PowerShell in its installation directory even when Codex receives --cd.
            location = "'" + cwd.replace("'","''") + "'"
            preamble += f"Set-Location -LiteralPath {location} -ErrorAction Stop\n"
            preamble += f"[IO.Directory]::SetCurrentDirectory({location})\n"
        source = preamble+command
        args = [shell,"-NoLogo","-NoProfile","-NonInteractive","-EncodedCommand",
                base64.b64encode(source.encode("utf-16-le")).decode("ascii")]
        if len(subprocess.list2cmdline(spec["argv"]+args).encode("utf-16-le"))//2 > WINDOWS_COMMAND_LIMIT:
            # The code still executes inside the sandbox. Redirected input avoids the Windows argv size limit.
            script_input = source.encode("utf-8")
            bootstrap = ("[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)\n"
                         "$code = [Console]::In.ReadToEnd()\n"
                         "if (!$code) { throw 'Game Loop Studio did not receive the script' }\n"
                         "& ([ScriptBlock]::Create($code))\n"
                         "if (!$?) { exit 1 }")
            args[-1] = base64.b64encode(bootstrap.encode("utf-16-le")).decode("ascii")
    else:
        args = ["/bin/sh","-c",command]
    with ExitStack() as streams:
        stdout = streams.enter_context(tempfile.TemporaryFile())
        stderr = streams.enter_context(tempfile.TemporaryFile())
        stdin = subprocess.DEVNULL
        if script_input is not None:
            stdin = streams.enter_context(tempfile.TemporaryFile())
            stdin.write(script_input)
            stdin.seek(0)
        child = subprocess.Popen(spec["argv"]+args,stdin=stdin,
                                 stdout=stdout,stderr=stderr,
                                 cwd=cwd,env=tool_env(spec["home"]),creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        try:
            outcome = {"type":"exit","exit_code":child.wait(timeout=timeout)}
        except subprocess.TimeoutExpired:
            if os.name=="nt":
                taskkill = shutil.which("taskkill.exe")
                if taskkill:
                    try:
                        subprocess.run([taskkill,"/PID",str(child.pid),"/T","/F"],stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
                    except (OSError,subprocess.TimeoutExpired):
                        pass
            if child.poll() is None:
                child.kill()
            child.wait()
            outcome = {"type":"timeout"}
        stdout.seek(0)
        stderr.seek(0)
        return {"stdout":stdout.read(limit).decode("utf-8","replace"),
                "stderr":stderr.read(limit).decode("utf-8","replace"),"outcome":outcome}


def local_shell_call(item, spec):
    action = item["action"]
    limit = action.get("max_output_length")
    cap = min(max(1,limit or 8192),65536)
    timeout = min(max(0.1,(action.get("timeout_ms") or 120000)/1000),3600)
    output = []
    for command in action["commands"]:
        print(json.dumps({"type":"item.started","item":{"type":"command_execution","command":command}},ensure_ascii=False),flush=True)
        result = run_shell(spec,command,timeout,cap)
        event = {"type":"command_execution","exit_code":result["outcome"].get("exit_code")}
        print(json.dumps({"type":"item.completed","item":event}),flush=True)
        output.append(result)
    reply = {"type":"shell_call_output","call_id":item["call_id"],"output":output}
    if limit is not None:
        reply["max_output_length"] = limit
    return reply


def run_agent(key, args, prompt, schema, spec, output):
    content = [{"type":"input_text","text":prompt}]
    for image in spec["images"]:
        path = Path(image)
        mime = mimetypes.guess_type(path.name)[0]
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        content.append({"type":"input_image","image_url":f"data:{mime};base64,{data}","detail":"auto"})
    history = [{"role":"user","content":content}]
    counters = {"input_tokens":0,"output_tokens":0,"total_tokens":0,"input_tokens_details":{"cached_tokens":0}}
    for _ in range(64):
        response = ask(key,args.model,history,schema,args.effort,shell=True)
        output["model"] = response.get("model",args.model)
        usage = response.get("usage")
        if usage:
            for field in ("input_tokens","output_tokens","total_tokens"):
                counters[field] += usage.get(field,0)
            counters["input_tokens_details"]["cached_tokens"] += (usage.get("input_tokens_details") or {}).get("cached_tokens",0)
            output["usage"] = counters
        messages = response.get("output",[])
        calls = [item for item in messages if item.get("type")=="shell_call"]
        if not calls or response.get("status")!="completed":
            return receipt(response,shell=True)
        history.extend(messages)
        history.extend(local_shell_call(item,spec) for item in calls)
    raise ReceiptError("本轮达到工具调用轮数上限，已停止执行")


def http_error(exc):
    details = {
        400:"请检查模型是否支持本工单需要的工具与结构化输出，以及工单是否超长",
        401:"请检查绑定的 API Key",
        403:"请检查 API Key 所属项目、权限和服务可用性",
        404:"请检查模型 ID 和 API 项目的模型访问权限",
        429:"请求被限流或 API 项目额度不足，请检查速率限制和账单",
    }
    detail = details.get(exc.code,"服务调用失败")
    retry = exc.headers.get("Retry-After","") if exc.headers else ""
    if exc.code==429 and retry.isascii() and retry.isdecimal() and len(retry)<=8:
        detail += f"。Try again in {retry} seconds"
    return f"OpenAI API HTTP {exc.code} · {detail}"


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--schema",type=Path,required=True)
    parser.add_argument("--model",default=DEFAULT_MODEL)
    parser.add_argument("--effort",choices=("low","medium","high","xhigh","max"),default="")
    parser.add_argument("--shell-spec",type=Path)
    args = parser.parse_args(argv)
    key = os.environ.pop("GLS_CHATGPTAPI_KEY","")
    if not key:
        print("请给 ChatGPT API 工人绑定 OpenAI API Key",file=sys.stderr)
        return 1
    output = {}
    try:
        prompt = sys.stdin.read()
        schema = json.loads(args.schema.read_text("utf-8"))
        if args.shell_spec:
            spec = json.loads(args.shell_spec.read_text("utf-8"))
            output["result"] = run_agent(key,args,prompt,schema,spec,output)
        else:
            response = ask(key,args.model,prompt,schema,args.effort)
            output = {"model":response.get("model",args.model),"usage":response.get("usage")}
            output["result"] = receipt(response)
    except HTTPError as exc:
        with exc:
            print(http_error(exc),file=sys.stderr)
    except (URLError,TimeoutError) as exc:
        message = "OpenAI API 响应超时" if isinstance(getattr(exc,"reason",exc),TimeoutError) else "连接 OpenAI API 失败（network）"
        print(message,file=sys.stderr)
    except ReceiptError as exc:
        print(exc,file=sys.stderr)
    except (ValueError,OSError,KeyError,TypeError,AttributeError):
        print("OpenAI API 回件或配置格式无效",file=sys.stderr)
    if output:
        print(json.dumps(output,ensure_ascii=False).replace(key,"[redacted]"))
    return 0 if "result" in output else 1


if __name__=="__main__":
    raise SystemExit(main())
