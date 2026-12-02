#!/usr/bin/env python3
"""
ЛР2 «Сучасні інженерні мережеві технології»
Інвентаризація Compose-проєкту ЛР1 через Docker CLI (Paramiko/SSH) і Docker Engine API
(Docker SDK for Python через SSH), перевірка мережі, HTTP-перевірка, порівняння CLI/API,
режим періодичного моніторингу.

Приклади запуску:
  python lab2.py --host 192.168.64.5 --user tymur --project lr1 \
                 --proxy-url http://192.168.64.5:8080/ --proxy-service nginx
  python lab2.py ... --monitor 10          # високий рівень: моніторинг кожні 10 с
  python lab2.py ... --demo-errors         # п.4.4: обробка помилки команди та недоступного вузла
"""
import argparse
import csv
import json
import re
import socket
import sys
import time
from datetime import datetime, timezone

import docker
import paramiko
import requests


# ---------------------------------------------------------------- допоміжне
def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm_time(ts: str) -> str:
    """'2026-11-30T10:00:00.123456789Z' -> '2026-11-30T10:00:00Z' (однаковий формат для CLI і API)."""
    return ts[:19] + "Z" if ts else ""


def make_container(service, cid, image, state, started_at, networks, ports) -> dict:
    """Спільна нормалізована структура контейнера для CLI і API."""
    return {
        "service": service,
        "id": cid,
        "image": image,
        "state": state,
        "started_at": norm_time(started_at),
        "networks": dict(sorted(networks.items())),  # {мережа: IP}
        "ports": sorted(set(ports)),                 # ["80/tcp->0.0.0.0:8080", ...]
    }


# ---------------------------------------------------------------- SSH + Docker CLI
class SSHRunner:
    def __init__(self, host, user, port=22, key=None):
        self.client = paramiko.SSHClient()
        self.client.load_system_host_keys()                         # ключ хоста з ~/.ssh/known_hosts
        self.client.set_missing_host_key_policy(paramiko.RejectPolicy())
        # Пароль не передаємо: автентифікація ключем (ssh-agent або ~/.ssh/id_*)
        self.client.connect(host, port=port, username=user, key_filename=key,
                            timeout=5, look_for_keys=True, allow_agent=True)

    def run(self, cmd: str, timeout=10):
        """Повертає (код_виходу, stdout, stderr)."""
        _, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode().strip()
        err = stderr.read().decode().strip()
        rc = stdout.channel.recv_exit_status()
        return rc, out, err

    def run_ok(self, cmd: str) -> str:
        rc, out, err = self.run(cmd)
        if rc != 0:
            raise RuntimeError(f"Команда завершилась з кодом {rc}: {cmd}\n{err}")
        return out

    def close(self):
        self.client.close()


def parse_docker_port(text: str) -> list:
    """'80/tcp -> 0.0.0.0:8080' / '80/tcp -> [::]:8080' -> '80/tcp->0.0.0.0:8080' / '80/tcp->:::8080'."""
    ports = []
    for line in text.splitlines():
        if "->" not in line:
            continue
        cport, host = [p.strip() for p in line.split("->", 1)]
        host_ip, host_port = host.rsplit(":", 1)
        ports.append(f"{cport}->{host_ip.strip('[]')}:{host_port}")
    return ports


def collect_cli(ssh: SSHRunner, project: str) -> dict:
    hostname = ssh.run_ok("hostname")
    ps = ssh.run_ok(
        f"docker ps -a --no-trunc --filter label=com.docker.compose.project={project} "
        "--format '{{.ID}} {{.Image}} {{.State}}'"
    )
    containers = []
    for line in ps.splitlines():
        cid, image, state = line.split()
        service, started = ssh.run_ok(
            "docker inspect --format "
            "'{{index .Config.Labels \"com.docker.compose.service\"}} {{.State.StartedAt}}' " + cid
        ).split()
        nets_raw = ssh.run_ok(
            "docker inspect --format "
            "'{{range $name, $network := .NetworkSettings.Networks}}"
            "{{println $name $network.IPAddress}}{{end}}' " + cid
        )
        networks = {}
        for nl in nets_raw.splitlines():
            parts = nl.split()
            if parts:
                networks[parts[0]] = parts[1] if len(parts) > 1 else ""
        _, port_out, _ = ssh.run(f"docker port {cid}")  # у зупиненого контейнера вивід порожній
        containers.append(make_container(service, cid, image, state, started,
                                         networks, parse_docker_port(port_out)))
    return {"source": "cli", "hostname": hostname, "project": project,
            "collected_at": now_iso(),
            "containers": sorted(containers, key=lambda c: c["service"])}


# ---------------------------------------------------------------- Docker Engine API (SDK)
def api_client(host, user, port=22):
    # Docker SDK відкриває SSH-тунель до /var/run/docker.sock на VM і шле туди HTTP-запити Engine API
    return docker.DockerClient(base_url=f"ssh://{user}@{host}:{port}", timeout=10)


def container_from_api(c) -> dict:
    a = c.attrs
    networks = {n: v.get("IPAddress", "") for n, v in (a["NetworkSettings"]["Networks"] or {}).items()}
    ports = []
    for cport, binds in (a["NetworkSettings"]["Ports"] or {}).items():
        for b in binds or []:                       # None -> порт не опубліковано на хост
            ports.append(f"{cport}->{b['HostIp']}:{b['HostPort']}")
    return make_container(c.labels.get("com.docker.compose.service", ""), c.id,
                          a["Config"]["Image"], a["State"]["Status"], a["State"]["StartedAt"],
                          networks, ports)


def list_project(client, project):
    return client.containers.list(
        all=True, filters={"label": f"com.docker.compose.project={project}"})


def collect_api(client, project: str) -> dict:
    containers = [container_from_api(c) for c in list_project(client, project)]
    return {"source": "api", "hostname": client.info()["Name"], "project": project,
            "collected_at": now_iso(),
            "containers": sorted(containers, key=lambda c: c["service"])}


# ---------------------------------------------------------------- перевірки
def network_table(snapshot: dict) -> dict:
    table = {}
    for c in snapshot["containers"]:
        for net in c["networks"]:
            table.setdefault(net, []).append(c["service"])
    return {k: sorted(v) for k, v in sorted(table.items())}


def check_port_publishing(snapshot: dict, proxy_service: str) -> list:
    """Порушення: публікація портів у будь-кого, крім веб-проксі, або її відсутність у проксі."""
    violations = []
    for c in snapshot["containers"]:
        if c["service"] != proxy_service and c["ports"]:
            violations.append(f"{c['service']} ({c['id'][:12]}): {', '.join(c['ports'])}")
        if c["service"] == proxy_service and not c["ports"]:
            violations.append(f"{c['service']}: веб-проксі не має прив'язки порту до хоста")
    return violations


def http_check(url: str, n=2) -> list:
    results = []
    for i in range(n):
        try:
            r = requests.get(url, timeout=5)
            # лічильник відвідувань: поле "hits" у JSON-відповіді Flask (лічильник у Redis)
            m = re.search(r'"hits"\s*:\s*(\d+)', r.text)
            results.append({"try": i + 1, "status": r.status_code,
                            "elapsed_s": round(r.elapsed.total_seconds(), 4),
                            "counter": int(m.group(1)) if m else None,
                            "body": r.text.strip()[:120]})
        except requests.RequestException as e:
            results.append({"try": i + 1, "status": None, "elapsed_s": None,
                            "counter": None, "body": f"ERROR: {e}"})
    return results


def compare(cli: dict, api: dict) -> list:
    diffs = []
    c_map = {c["id"]: c for c in cli["containers"]}
    a_map = {c["id"]: c for c in api["containers"]}
    for cid in c_map.keys() - a_map.keys():
        diffs.append(f"{c_map[cid]['service']}: є лише в CLI ({cid[:12]})")
    for cid in a_map.keys() - c_map.keys():
        diffs.append(f"{a_map[cid]['service']}: є лише в API ({cid[:12]})")
    for cid in c_map.keys() & a_map.keys():
        for field in ("state", "networks", "ports", "image", "started_at"):
            if c_map[cid][field] != a_map[cid][field]:
                diffs.append(f"{c_map[cid]['service']}.{field}: CLI={c_map[cid][field]} "
                             f"API={a_map[cid][field]}")
    return diffs


# ---------------------------------------------------------------- моніторинг (високий рівень)
def monitor(client, project, url, interval, out="monitoring.csv"):
    containers = list_project(client, project)
    services = sorted(c.labels["com.docker.compose.service"] for c in containers)
    fields = ["timestamp", *services, "http_status", "elapsed_s", "error"]
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        print(f"Моніторинг кожні {interval} с → {out} (Ctrl+C для зупинки)")
        try:
            while True:
                row = {"timestamp": now_iso()}
                for c in containers:
                    try:
                        c.reload()                       # свіжий стан з Engine API
                        row[c.labels["com.docker.compose.service"]] = c.status
                    except docker.errors.NotFound:      # контейнер видалено/перестворено
                        containers = list_project(client, project)
                        break
                try:
                    r = requests.get(url, timeout=5)
                    row.update(http_status=r.status_code,
                               elapsed_s=round(r.elapsed.total_seconds(), 4), error="")
                except requests.RequestException as e:   # невдалий запит не зупиняє моніторинг
                    row.update(http_status="ERR", elapsed_s="", error=type(e).__name__)
                w.writerow(row)
                f.flush()
                print(row)
                time.sleep(interval)
        except KeyboardInterrupt:
            print("Моніторинг зупинено")


# ---------------------------------------------------------------- п.4.4: демонстрація помилок
def demo_errors(args):
    ssh = SSHRunner(args.host, args.user, args.port, args.key)
    rc, out, err = ssh.run("docker inspect no_such_container")
    print(f"[помилка команди] rc={rc}, stderr: {err}")
    ssh.close()
    try:
        SSHRunner("192.0.2.1", args.user)                # TEST-NET-1, гарантовано недоступна
    except (socket.timeout, TimeoutError, OSError, paramiko.SSHException) as e:
        print(f"[недоступний вузол] {type(e).__name__}: {e}")


# ---------------------------------------------------------------- main
def main():
    p = argparse.ArgumentParser(description="ЛР2: інвентаризація Docker через CLI та Engine API")
    p.add_argument("--host", required=True)
    p.add_argument("--user", required=True)
    p.add_argument("--port", type=int, default=22)
    p.add_argument("--key", default=None, help="шлях до приватного ключа (за замовчуванням ssh-agent/~/.ssh)")
    p.add_argument("--project", required=True, help="назва Compose-проєкту ЛР1")
    p.add_argument("--proxy-url", required=True)
    p.add_argument("--proxy-service", default="nginx", help="назва сервісу веб-проксі в compose")
    p.add_argument("--monitor", type=int, metavar="SEC", help="інтервал моніторингу, с")
    p.add_argument("--demo-errors", action="store_true")
    args = p.parse_args()

    if args.demo_errors:
        return demo_errors(args)

    client = api_client(args.host, args.user, args.port)
    if args.monitor:
        return monitor(client, args.project, args.proxy_url, args.monitor)

    # 1-2. CLI через SSH
    try:
        ssh = SSHRunner(args.host, args.user, args.port, args.key)
    except (OSError, paramiko.SSHException) as e:
        sys.exit(f"SSH-з'єднання не встановлено: {e}")
    print(ssh.run_ok("docker info --format '{{.ServerVersion}} {{.Name}}'"))
    print(ssh.run_ok(f"docker compose -p {args.project} ps"))
    cli = collect_cli(ssh, args.project)
    ssh.close()

    # 3. API через SSH
    api = collect_api(client, args.project)
    if not cli["containers"] and not api["containers"]:
        sys.exit(f"Контейнерів Compose-проєкту '{args.project}' не знайдено. "
                 "Перевір назву: docker compose ls")

    # 5. Мережева конфігурація
    table = network_table(api)
    violations = check_port_publishing(api, args.proxy_service)
    print("\nМережа → контейнери:")
    for net, svcs in table.items():
        print(f"  {net}: {', '.join(svcs)}")
    print("Публікація портів:", "відповідає вимогам" if not violations else violations)

    # 6. HTTP через веб-проксі
    http = http_check(args.proxy_url)
    for h in http:
        print(f"HTTP #{h['try']}: {h['status']} за {h['elapsed_s']} с — {h['body']}")
    c1, c2 = http[0]["counter"], http[1]["counter"]
    chain_ok = c1 is not None and c2 is not None and c2 > c1
    print("Ланцюжок проксі → застосунок → БД:", "підтверджено" if chain_ok else "НЕ підтверджено")

    # 7. Порівняння CLI vs API (+ повторне опитування API, якщо є відмінності)
    diffs = compare(cli, api)
    if diffs:
        api2 = collect_api(client, args.project)
        persistent = compare(cli, api2)
        cause = ("помилка обробки (відмінності повторюються)" if persistent
                 else "зміна стану між опитуваннями (після повтору зникли)")
        diffs.append(f"Висновок: {cause}")
    print("CLI vs API:", "збігаються" if not diffs else "\n  " + "\n  ".join(diffs))

    # 4, 8. Збереження
    with open("inventory.json", "w", encoding="utf-8") as f:
        json.dump({"cli": cli, "api": api}, f, ensure_ascii=False, indent=2)

    with open("report.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["check", "result", "details"])
        for net, svcs in table.items():
            w.writerow(["network", net, "; ".join(svcs)])
        w.writerow(["port_publishing", "OK" if not violations else "FAIL",
                    "відповідає вимогам" if not violations else "; ".join(violations)])
        for h in http:
            w.writerow([f"http_{h['try']}", h["status"], f"{h['elapsed_s']} s; {h['body']}"])
        w.writerow(["chain_proxy_app_db", "OK" if chain_ok else "FAIL", f"counter {c1} -> {c2}"])
        w.writerow(["cli_vs_api", "OK" if not diffs else "DIFF", "; ".join(diffs)])
    print("\nЗбережено: inventory.json, report.csv")


if __name__ == "__main__":
    main()