import subprocess
import typing
import paramiko
import time
import socket
from multiprocessing import Process
import psutil
import pathlib
import networkx as nx

server_proc: typing.Union[Process, None] = None

# Глобальные настройки бездисковой загрузки VM (заполняются перед вызовом construct_and_start_vm)
VM_KERNEL_PATH = "/srv/nfs/vm-root/boot/vmlinuz"
VM_INITRD_PATH = "/srv/nfs/vm-root/boot/initrd.img"
NFS_SERVER_IP = "YOUR NFS IP"          # IP NFS-сервера
NFS_ROOT_PATH = "/srv/nfs/vm-root"       # экспортируемый каталог с корнем гостя
OVERLAY_MODE = "tmpfs"                   # или "nfs" – выбор стратегии записи изменений
OVERLAY_NFS_UPPER = "/srv/nfs/overlays/vm-{vm_id}"
OVERLAY_NFS_WORK = "/srv/nfs/overlays/vm-{vm_id}-work"

vm_configs: dict[int, dict] = {}

def load_vm_configs_from_gml(gml_path: pathlib.Path):
    """
    Загружает конфигурации виртуальных машин из GML-файла виртуальной топологии.
    Ожидает атрибуты узлов: id, hostname, type, phys_hostname, ip, cores, ram.
    Возвращает словарь {vm_id: {"hostname": str, "ip": str, "cores": int, "ram": int, "interfaces": []}}
    """
    global vm_configs
    graph = nx.read_gml(gml_path, "id")
    vm_configs.clear()
    for node_id, data in graph.nodes(data=True):
        if data.get("type") == "machine":
            vm_configs[node_id] = {
                "hostname": data["hostname"],
                "ip": data.get("ip"),          # основной IP (loopback или управляющий)
                "cores": data.get("cores", 1),
                "ram": data.get("ram", 256),
                "interfaces": []               # будут добавлены позже при построении каналов
            }
    return vm_configs

def start_server():
    stop_server()
    global server_proc
    server_proc = Process(target=start_server_daemon)
    server_proc.start()

def stop_server():
    global server_proc
    if server_proc is not None:
        server_proc.kill()
        server_proc = None

def start_server_daemon():
    cmd_str = "iperf -s -u"
    subprocess.run(cmd_str, shell=True, capture_output=True)

def test_speed(ip):
    cmd_str = "iperf -u -f K -b 10G -c {0}"
    proc = subprocess.run(cmd_str.format(ip), shell=True, capture_output=True)
    lines = proc.stdout.decode().split("\n")
    words = list(filter(lambda x: len(x) > 0, map(lambda x: x.split(), lines)))
    speed = words[-1][-6]
    return speed

def test_rtt(ip):
    cmd_str = "ping {0} -c 10"
    proc = subprocess.run(cmd_str.format(ip), shell=True, capture_output=True)
    lines = proc.stdout.decode().split("\n")
    words = list(filter(lambda x: len(x) > 0, map(lambda x: x.split(), lines)))
    name, timings = words[-1][1].split('/'), words[-1][-2].split('/')
    res = dict(zip(name, timings))
    return res["avg"]

def prepare_for_vms():
    """Подготовка хоста: создание необходимых bridge, каталогов для NFS-оверлеев."""
    command = """mkdir -p /srv/nfs/overlays
ovs-vsctl add-br br0 2>/dev/null || true
"""
    subprocess.run(command, shell=True, capture_output=True)

def construct_and_start_vm(id_and_hostname, nets):
    """
    Запускает виртуальную машину бездисковым способом:
    - создаёт tap-интерфейсы и настраивает tc (задержки/полоса)
    - запускает QEMU с -kernel, -initrd, -append
    - передаёт параметры NFS-корня и overlay
    """
    vm_id, hostname = id_and_hostname
    config = vm_configs.get(vm_id, {})
    cores = config.get("cores", 1)
    ram_mb = config.get("ram", 256)

    script_launch = [
        "#!/bin/bash",
        "set -e",
        ""
    ]

    qemu_args = [
        "qemu-system-x86_64",
        "-daemonize",
        "-enable-kvm",
        f"-m {ram_mb}",
        f"-smp {cores}",
        "-nographic",
        "-serial mon:stdio"
    ]

    # append
    kernel_cmdline = [
        "root=/dev/nfs",
        f"nfsroot={NFS_SERVER_IP}:{NFS_ROOT_PATH}",
        "rw",
        "ip=dhcp", 
        "console=ttyS0"
    ]

    # Обработка стратегии overlay
    if OVERLAY_MODE == "tmpfs":
        kernel_cmdline.append("overlayroot=tmpfs")
    elif OVERLAY_MODE == "nfs":
        upper = OVERLAY_NFS_UPPER.format(vm_id=vm_id)
        work = OVERLAY_NFS_WORK.format(vm_id=vm_id)
        subprocess.run(f"mkdir -p {upper} {work}", shell=True)
        kernel_cmdline.append(
            f"overlayroot=overlayfs:lowerdir=/,upperdir={upper},workdir={work}"
        )

    # nets – список кортежей (dst_ip, src_ip, speed, delay, vlanid)
    for idx, net in enumerate(nets):
        # guest_ip, peer_ip, speed, delay, vlanid = net
        # Определяем физический интерфейс хоста, через который идёт VLAN (по peer_ip)
        phys_iface = None
        for iface, addrs in psutil.net_if_addrs().items():
            for addr in addrs:
                if addr.family == socket.AF_INET and addr.address == peer_ip:
                    phys_iface = iface
                    break
            if phys_iface:
                break
        if not phys_iface:
            phys_iface = "eth0"   # fallback

        tap_name = f"tap{vm_id}_{idx}"
        mac = f"52:54:00:00:{vm_id:02x}:{idx:02x}"
        guest_netmask = "24" 

        # tap и tc
        script_launch.extend([
            f"ovs-vsctl --may-exist add-br br_{phys_iface}",
            f"ovs-vsctl --may-exist add-port br_{phys_iface} {phys_iface} vlan_mode=trunk",
            f"ip link set {phys_iface} up",

            f"ovs-vsctl --if-exists del-port br_{phys_iface} {tap_name}",
            f"ip link delete {tap_name} 2>/dev/null || true",
            f"ip tuntap add dev {tap_name} mode tap user `whoami`",
            f"ip link set {tap_name} up",
            f"tc qdisc del dev {tap_name} root 2>/dev/null || true",
            f"tc qdisc add dev {tap_name} root handle 1: netem delay {delay}ms",
            f"tc qdisc add dev {tap_name} parent 1: handle 10: tbf rate {speed*8}kbit burst 1000000 latency 20ms",
            f"ovs-vsctl add-port br_{phys_iface} {tap_name} tag={vlanid}",
            f"ovs-vsctl set port br_{phys_iface} trunks=[]",
            f"ovs-vsctl set bridge br_{phys_iface} vlan_filtering=true"
        ])

        # Добавляем интерфейс в QEMU
        qemu_args.extend([
            f"-netdev tap,id=net{idx},ifname={tap_name},script=no,downscript=no",
            f"-device virtio-net-pci,netdev=net{idx},mac={mac}"
        ])

        # ip=<client-ip>::<gateway-ip>:<netmask>:<hostname>:<interface>:none
        kernel_cmdline.append(
            f"ip={guest_ip}::{peer_ip}:{guest_netmask}:{hostname}-eth{idx}:eth{idx}:none"
        )
        guest_interfaces.append((f"eth{idx}", guest_ip, guest_netmask))

    # user-mode для SSH
    qemu_args.extend([
        f"-netdev user,id=mgmt,hostfwd=tcp::22{vm_id:02x}-:22",
        "-device virtio-net-pci,netdev=mgmt,mac=52:54:00:00:ff:99"
    ])

    # Формируем полную команду QEMU
    qemu_cmd = (
        f"{' '.join(qemu_args)} "
        f"-kernel {VM_KERNEL_PATH} "
        f"-initrd {VM_INITRD_PATH} "
        f"-append \"{' '.join(kernel_cmdline)}\""
    )
    script_launch.append(qemu_cmd)

    # Запись и выполнение скрипта
    launch_sh_file = f"{hostname}_launch.sh"
    with open(launch_sh_file, "w") as f:
        f.write("\n".join(script_launch))

    subprocess.run(f"chmod 777 {launch_sh_file}", shell=True)
    subprocess.run(f"./{launch_sh_file}", shell=True)

    # Сохраняем информацию об интерфейсах гостя в глобальный словарь,
    # чтобы позже использовать в OSPF конфигурации (основной модуль)
    if "guest_interfaces" not in vm_configs[vm_id]:
        vm_configs[vm_id]["guest_interfaces"] = guest_interfaces