#!/usr/local/python
# -*- coding: utf-8 -*-
'''
用例说明：
1. L1 环境由 Firecracker 测试套件进入，L2 使用 Firecracker 作为 VMM
2. L2 镜像中集成内存读写测试工具（stress-ng）
'''

import re

import pytest

from libs.modules.pvm.basecase.pvm_basecase import (
    FirecrackerPvmBaseCase,
    inject_pvm_basecase_dependencies,
)

# ===== 本用例可按需调整的参数 =====
L2_INSTANCE = "0"


class TestPVML2Vm12(FirecrackerPvmBaseCase):
    """验证 Firecracker 下 L2 虚拟机内存读写压力功能正常

    CaseNumber:
        test_pvm_L2_vm_12
    RunLevel:
        Level 1
    EnvType:

    CaseName:
        验证 Firecracker 下 L2 虚拟机内存读写压力功能正常
    PreCondition:
        P1.成功编译L2层虚拟机镜像，镜像中集成内存读写测试工具（stress-ng）
    TestStep:
        S1.通过Firecracker方式启动L1环境，在L1虚拟机中安装PVM的ko文件
        S2.在L1虚拟机中启动L2虚拟机
        S3.在L2虚拟机使用内存读写测试工具进行读写测试，构造一定读写压力混合读写几分钟
        S4.删除L2虚拟机
    ExpectedResult:
        E1.L1环境启动成功，PVM的ko文件安装成功
        E2.可以成功启动L2虚拟机，内核加载成功，日志记录相关信息
        E3.读写功能正常，L1和L2虚拟机功能不受影响，两层虚拟机内核日志不出现报错
        E4.删除虚拟机成功
    Author:
        LoneRock
    """

    # ===== 前置资源路径 =====
    PVM_KO = "/root/pvm/arch/arm64/kvm/kvm-pvm.ko"
    L2_ROOTFS = "/root/fc/ir8.cpio.gz"

    def setup_method(self):
        self.vm_ssh = None
        self.l2_started = False
        self.l2_ip = None
        self.l2_instance = L2_INSTANCE

        self.logStep("P1.成功编译L2层虚拟机镜像，镜像中集成内存读写测试工具（stress-ng）")
        self.enter_l1_vm()
        rc, out = self.console_exec(f'ls -l {self.L2_ROOTFS}')
        self.assertEqual(rc, 0, f"L2 根文件系统镜像不存在: {self.L2_ROOTFS}")

        self.logStep("S1.通过Firecracker方式启动L1环境，在L1虚拟机中安装PVM的ko文件")
        rc, out = self.console_exec(f'insmod {self.PVM_KO} 2>/dev/null; '
                                    f'lsmod | grep -w kvm_pvm')
        self.assertEqual(rc, 0,
                         f"kvm-pvm.ko 加载失败（或插入后 lsmod 不可见）: {self.PVM_KO}")
        self.logInfo(f"kvm-pvm.ko 已加载: {out.splitlines()[0].strip() if out else ''}")

    def teardown_method(self):
        if self.l2_started and self.vm_ssh:
            self.destroy_l2_vm(self.l2_instance)
        self.l2_started = False
        self.release_l1_console()

    @pytest.mark.case_info(level='P1', type='Functional')
    def test_pvm_L2_vm_12(self):
        """测试 Firecracker 下 L2 虚拟机内存读写压力功能正常"""
        err_pat = '[O]ops:|[B]UG:|[K]ernel panic|[C]all trace|[I]/O error'

        def dmesg_baseline(exec_fn) -> int:
            rc, out = exec_fn('dmesg | wc -l')
            return next((int(ln) for ln in (out or '').splitlines()
                         if ln.strip().isdigit()), 0)

        def dmesg_errors(exec_fn, baseline: int) -> list:
            rc, out = exec_fn(
                f'dmesg | tail -n +{baseline + 1} | grep -iE "{err_pat}"')
            return [ln.strip() for ln in (out or '').splitlines()
                    if re.search(err_pat, ln, re.I)]

        self.logStep("E1.L1环境启动成功，PVM的ko文件安装成功")
        self.logInfo("L1 已进入，kvm-pvm.ko 已加载")

        self.logStep("S2.在L1虚拟机中启动L2虚拟机")
        self.start_l2_vm(L2_INSTANCE)

        self.logStep("E2.可以成功启动L2虚拟机，内核加载成功，日志记录相关信息")
        rc, out = self.console_exec(f'ping -c 3 -W 2 {self.l2_ip}')
        self.assertEqual(rc, 0,
                         f"启动后 L2 ({self.l2_ip}) ping 不通，网络未就绪: {out[-300:]}")
        rc, out = self.l2_ssh_exec('uname -r')
        self.assertEqual(rc, 0, f"L2 内核未加载（uname -r 失败）: {out[-300:]}")
        self.logInfo(f"L2 ({self.l2_ip}) 启动成功，内核版本: "
                     f"{out.splitlines()[-1].strip() if out else ''}")

        self.logStep("S3.在L2虚拟机使用内存读写测试工具进行读写测试，"
                     "构造一定读写压力混合读写几分钟")
        rc, out = self.l2_ssh_exec('command -v stress-ng')
        self.assertEqual(rc, 0, f"L2 镜像未集成 stress-ng: {out[-300:]}")
        baseline_l1 = dmesg_baseline(self.console_exec)
        baseline_l2 = dmesg_baseline(self.l2_ssh_exec)
        rc, out = self.l2_ssh_exec(
            'stress-ng --cpu 2 --vm 1 --vm-bytes 2G --timeout 120s --metrics-brief',
            timeout=240)

        self.logStep("E3.读写功能正常，L1和L2虚拟机功能不受影响，"
                     "两层虚拟机内核日志不出现报错")
        self.assertEqual(rc, 0,
                         f"L2 内 stress-ng 内存读写压力测试失败: {out[-500:]}")
        self.logInfo(f"stress-ng 执行完成，输出尾部: "
                     f"{out.strip().splitlines()[-1] if out else ''}")
        rc, _ = self.l2_ssh_exec('true')
        self.assertEqual(rc, 0, "压力测试后 L2 失去响应，功能受影响")
        rc, out = self.console_exec(f'ping -c 3 -W 2 {self.l2_ip}')
        self.assertEqual(rc, 0, "压力测试后 L1 到 L2 网络不通，L1 功能受影响")
        errs = dmesg_errors(self.l2_ssh_exec, baseline_l2)
        self.assertEqual(len(errs), 0, f"L2 内核日志出现报错: {errs[:20]}")
        errs = dmesg_errors(self.console_exec, baseline_l1)
        self.assertEqual(len(errs), 0, f"L1 内核日志出现报错: {errs[:20]}")
        self.logInfo("压测期间两层虚拟机内核日志均无报错，L1/L2 功能不受影响")

        self.logStep("S4.删除L2虚拟机")
        self.destroy_l2_vm(L2_INSTANCE)
        self.l2_started = False

        self.logStep("E4.删除虚拟机成功")
        self.verify_l2_destroyed(L2_INSTANCE)
