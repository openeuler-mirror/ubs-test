#!/usr/local/python
# -*- coding: utf-8 -*-
'''
用例说明：
1. L1镜像部署时已经备好，/root目录下自带pvm代码，ko在/root/pvm/arch/arm64/kvm/kvm-pvm.ko
'''

import re

import pytest

from libs.modules.pvm.basecase.pvm_basecase import PvmBaseCase

class TestPVML2AndroidVm02(PvmBaseCase):
    """验证L2层安卓沙箱虚拟机基本功能正常

    CaseNumber:
        test_pvm_L2_android_vm_02
    RunLevel:
        Level P1
    EnvType:

    CaseName:
        验证L2层安卓沙箱虚拟机基本功能正常
    PreCondition:
        P1、完成L1虚拟机的安装部署，功能正常
        P2、在L1虚拟机中安装PVM的ko文件
        P3、准备好L2层安卓虚拟机镜像
        P4、部署完成Android world
    TestStep:
        S1、在L1虚拟机中启动2个L2安卓沙箱虚拟机，初始化环境图形UI渲染正常
        S2、在L2VM1中打开某应用（可以使用ADB命令操作），使用ADB命令杀死应用进程
        S3、在L2VM2中使用ADB命令创建删除读写文件，设置时钟和闹钟功能正常，打开WLAN，截图并保存到L1虚拟机
        S4、在L2VM2中使用ADB命令查看系统内核信息、安卓版本信息、查看内存与cpu信息
        S5、杀掉L2VM1，重启L2VM2
        S6、删除剩余L2虚拟机
    ExpectedResult:
        E1、可以成功启动L2安卓沙箱虚拟机，安卓系统加载成功
        E2、打开应用功能正常，进程存在，应用杀死后进程不存在
        E3、功能正常，文件可以读写，截图成功，图片文件存在
        E4、功能正常，信息可以查到
        E5、L2VM1进程成功被杀死，重启L2VM成功
        E6、删除L2安卓沙箱虚拟机成功
    Author:
        handongkang
    """

    # ===== 前置资源路径 =====
    PVM_KO = "/root/pvm/arch/arm64/kvm/kvm-pvm.ko"  # L1镜像自带 pvm 代码及 ko
    AW_PKG = "com.example.androidworld"             # Android World 应用包名
    SCREENSHOT = "/home/pvm_vm02_screenshot.png"    # 截图在 L1 上的保存路径

    # ===== 用例级状态（此处声明默认值；P3/test 经 self 赋值，teardown 读取）=====
    l2_template_alias = None  # L2 安卓镜像模板别名（P3 获取，S1 使用）
    l2_sandbox_ids = []       # 本用例创建的沙箱 ID 列表（teardown 兜底清理用）
    # 注意：可变对象。使用约定：先整体赋值（self.l2_sandbox_ids = [...]），
    # 再 append/remove —— 在整体赋值前直接增删会改到类属性本身，跨用例污染。
    l2_sandbox_ip = None      # 当前操作的沙箱 IP（adb 用）

    def setup_method(self):
        # P1、完成L1虚拟机的安装部署，功能正常（可进入）
        self.logStep("P1、完成L1虚拟机的安装部署，功能正常")
        self.enter_l1_vm()

        # P2、在L1虚拟机中安装PVM的ko文件（插入后 lsmod 可见）
        self.logStep("P2、在L1虚拟机中安装PVM的ko文件")
        rc, out = self.console_exec(f'insmod {self.PVM_KO} 2>/dev/null; '
                                    f'lsmod | grep -w kvm_pvm')
        self.assertEqual(rc, 0,
                         f"kvm-pvm.ko 加载失败（或插入后 lsmod 不可见）: {self.PVM_KO}")
        self.logInfo(f"kvm-pvm.ko 已加载: {out.splitlines()[0].strip() if out else ''}")

        # P3、准备好L2层安卓虚拟机镜像（template-list 存在即认为就绪，取最新一版）
        self.logStep("P3、准备好L2层安卓虚拟机镜像")
        self.l2_template_alias = self.get_latest_android_template()

        # P4、部署完成Android world
        self.logStep("P4、部署完成Android world")
        self.assertNotEqual(self.l2_template_alias, '',
                            "未取到可用的 L2 安卓镜像模板（返回空值）")

    def teardown_method(self):
        """测试清理：兜底销毁本用例创建的全部沙箱，并释放 L1 console 会话"""
        try:
            for sid in list(self.l2_sandbox_ids):
                if not self.android_sandbox_gone(sid):
                    self.android_sandbox_destroy(sid)
                    self.l2_sandbox_ids.remove(sid)
                    self.logInfo(f"teardown 已兜底销毁沙箱 {sid}")
        except Exception as e:
            self.logWarn(f"teardown 兜底销毁沙箱失败（可能 console 已断开）: {e}")
        finally:
            self.release_l1_console()

    @pytest.mark.case_info(level='P1', type='Functional')
    def test_pvm_L2_android_vm_02(self):
        """测试L2层安卓沙箱虚拟机基本功能正常"""

        self.logStep("S1、在L1虚拟机中启动2个L2安卓沙箱虚拟机，初始化环境图形UI渲染正常")
        # 绑定实例属性；每台沙箱创建/定位后立即登记，中途失败 teardown 才能兜底
        self.l2_sandbox_ids = []
        baseline = [r[0] for r in self.android_sandbox_list()]
        # 创建 L2VM1 并确认 running
        rc, out = self.create_android_sandbox(self.l2_template_alias)
        self.assertEqual(rc, 0, f"创建 L2VM1 失败 rc={rc}: {out[-300:]}")
        vm1_id, vm1_ip = self.get_new_android_sandbox(
            known_ids=baseline, status='running', timeout=120)
        self.assertNotEqual(vm1_id, '', "L2VM1 创建后 120s 内未查询到 running 状态的沙箱")
        self.l2_sandbox_ids.append(vm1_id)
        # 创建 L2VM2（排除基线与 VM1，取新建的那个）
        rc, out = self.create_android_sandbox(self.l2_template_alias)
        self.assertEqual(rc, 0, f"创建 L2VM2 失败 rc={rc}: {out[-300:]}")
        vm2_id, vm2_ip = self.get_new_android_sandbox(
            known_ids=set(baseline) | {vm1_id}, status='running', timeout=120)
        self.assertNotEqual(vm2_id, '', "L2VM2 创建后 120s 内未查询到 running 状态的沙箱")
        self.l2_sandbox_ids.append(vm2_id)
        # 等待两台 Android 启动完成（sys.boot_completed=1）
        self.android_wait_boot(vm1_ip)
        self.android_wait_boot(vm2_ip)
        self.logInfo(f"L2VM1({vm1_ip}) 与 L2VM2({vm2_ip}) 均已启动完成")

        self.logStep("E1、可以成功启动L2安卓沙箱虚拟机，安卓系统加载成功")

        self.logStep("S2、在L2VM1中打开某应用（可以使用ADB命令操作），使用ADB命令杀死应用进程")
        adb1 = f'adb -s {vm1_ip}:{self.ANDROID_ADB_PORT}'
        rc, out = self.console_exec(
            f'{adb1} shell "am start -W -n {self.AW_PKG}/.MainActivity"')
        self.assertIn('Status: ok', out, f"L2VM1 am start 启动应用失败: {out[-300:]}")
        rc, out = self.console_exec(
            f'{adb1} shell "ps -A -o USER,PID,NAME | grep androidworld"')
        self.assertIn(self.AW_PKG, out, "L2VM1 应用启动后进程未运行")
        # 杀死应用进程
        rc, out = self.console_exec(f'{adb1} shell "am force-stop {self.AW_PKG}"')
        self.assertEqual(rc, 0, f"L2VM1 am force-stop 失败: {out[-300:]}")

        self.logStep("E2、打开应用功能正常，进程存在，应用杀死后进程不存在")
        rc, out = self.console_exec(
            f'{adb1} shell "ps -A -o USER,PID,NAME | grep androidworld"')
        self.assertNotIn(self.AW_PKG, out, f"应用杀死后进程仍存在: {out[-300:]}")

        self.logStep("S3、在L2VM2中使用ADB命令创建删除读写文件，设置时钟和闹钟功能正常，打开WLAN，截图并保存到L1虚拟机")
        adb2 = f'adb -s {vm2_ip}:{self.ANDROID_ADB_PORT}'
        # 文件：创建、写入（断言 rc）
        rc, out = self.console_exec(
            f'{adb2} shell "mkdir -p /sdcard/pvm_test && '
            f'echo hello_pvm_sandbox > /sdcard/pvm_test/a.txt"')
        self.assertEqual(rc, 0, f"L2VM2 文件创建/写入失败: {out[-300:]}")
        # 文件：读取（单独 cat，命令回显不含内容字面量，断言才可证伪）
        rc, out = self.console_exec(f'{adb2} shell "cat /sdcard/pvm_test/a.txt"')
        self.assertEqual(rc, 0, f"L2VM2 文件读取失败: {out[-300:]}")
        self.assertIn('hello_pvm_sandbox', out, f"L2VM2 文件内容不符: {out[-300:]}")
        # 时钟：通过 AlarmManager 设置部署机当前时间（shell 无权限直接 date -s）
        rc, out = self.console_exec(f'{adb2} shell "cmd alarm set-time $(date +%s%3N)"')
        self.assertEqual(rc, 0, f"L2VM2 设置时钟失败: {out[-300:]}")
        # 闹钟：SET_ALARM intent 创建 7:30 闹钟
        rc, out = self.console_exec(
            f'{adb2} shell "am start -W -a android.intent.action.SET_ALARM '
            f'--ei android.intent.extra.alarm.HOUR 7 '
            f'--ei android.intent.extra.alarm.MINUTES 30 '
            f'--ez android.intent.extra.alarm.SKIP_UI true"')
        self.assertIn('Status: ok', out, f"L2VM2 创建闹钟失败: {out[-300:]}")
        # WLAN：打开（断言 rc），状态单独查询（其输出含 enabled 才算通过）
        rc, out = self.console_exec(f'{adb2} shell "cmd wifi set-wifi-enabled enabled"')
        self.assertEqual(rc, 0, f"L2VM2 打开 WLAN 失败: {out[-300:]}")
        rc, out = self.console_exec(f'{adb2} shell "cmd wifi status"')
        self.assertIn('enabled', out, f"L2VM2 WLAN 状态异常: {out[-300:]}")
        # 截图并保存到 L1
        rc, out = self.console_exec(f'{adb2} shell "screencap -p /sdcard/pvm_shot.png"')
        self.assertEqual(rc, 0, f"L2VM2 截图失败: {out[-300:]}")
        rc, out = self.console_exec(f'{adb2} pull /sdcard/pvm_shot.png {self.SCREENSHOT}')
        self.assertEqual(rc, 0, f"截图拉取到 L1 失败: {out[-300:]}")
        # 清理沙箱内测试文件
        rc, out = self.console_exec(
            f'{adb2} shell "rm -rf /sdcard/pvm_test /sdcard/pvm_shot.png"')

        self.logStep("E3、功能正常，文件可以读写，截图成功，图片文件存在")
        rc, out = self.console_exec(f'ls -l {self.SCREENSHOT} && file {self.SCREENSHOT}')
        self.assertIn('PNG', out, f"L1 上截图文件不存在或不是 PNG: {out[-300:]}")
        self.logInfo(f"截图已保存到 L1: {self.SCREENSHOT}")

        self.logStep("S4、在L2VM2中使用ADB命令查看系统内核信息、安卓版本信息、查看内存与cpu信息")
        rc, out = self.console_exec(f'{adb2} shell "uname -a"')
        self.assertIn('Linux', out, f"L2VM2 内核信息查询失败: {out[-300:]}")
        rc, out = self.console_exec(
            f'{adb2} shell "getprop ro.build.version.release"')
        # 只认纯版本号行（如 14 / 14.0.0），命令回显中的非数字行不算查询成功
        ver = next((ln.strip() for ln in (out or '').splitlines()
                    if re.fullmatch(r'\d+(\.\d+)*', ln.strip())), '')
        self.assertNotEqual(ver, '', f"L2VM2 安卓版本查询为空: {out[-300:]}")
        rc, out = self.console_exec(f'{adb2} shell "free -h"')
        self.assertIn('Mem:', out, f"L2VM2 内存信息查询失败: {out[-300:]}")
        rc, out = self.console_exec(f'{adb2} shell "nproc"')
        cpu = next((ln.strip() for ln in (out or '').splitlines()
                    if ln.strip().isdigit()), '')
        self.assertNotEqual(cpu, '', f"L2VM2 CPU 信息查询为空: {out[-300:]}")

        self.logStep("E4、功能正常，信息可以查到")

        self.logStep("S5、杀掉L2VM1，重启L2VM2")
        # 杀掉（销毁）L2VM1
        rc, out = self.android_sandbox_destroy(vm1_id)
        self.assertEqual(rc, 0, f"杀掉 L2VM1 失败 rc={rc}: {out[-300:]}")
        self.l2_sandbox_ids.remove(vm1_id)
        # 重启 L2VM2：当前环境无可靠原地重启（操作文档 1.3 节，adb reboot 不可用），
        # 按冷重启语义执行：销毁后从模板重建
        rc, out = self.android_sandbox_destroy(vm2_id)
        self.assertEqual(rc, 0, f"销毁 L2VM2 失败 rc={rc}: {out[-300:]}")
        self.l2_sandbox_ids.remove(vm2_id)
        rc, out = self.create_android_sandbox(self.l2_template_alias)
        self.assertEqual(rc, 0, f"重启（重建）L2VM2 失败 rc={rc}: {out[-300:]}")
        vm2_id, vm2_ip = self.get_new_android_sandbox(
            known_ids=set(baseline) | {vm1_id}, status='running', timeout=120)
        self.assertNotEqual(vm2_id, '', "重启后 120s 内未查询到新的 L2VM2")
        self.l2_sandbox_ids.append(vm2_id)
        self.android_wait_boot(vm2_ip)  # 重启后 IP 可能变化，等待新实例就绪
        self.l2_sandbox_ip = vm2_ip

        self.logStep("E5、L2VM1进程成功被杀死，重启L2VM成功")
        self.assertEqual(self.android_sandbox_gone(vm1_id), True,
                         f"L2VM1 {vm1_id} 销毁后仍在列表中")
        self.assertEqual(self.android_sandbox_status(vm2_id), 'running',
                         f"L2VM2 重启后状态不是 running")

        self.logStep("S6、删除剩余L2虚拟机")
        rc, out = self.android_sandbox_destroy(vm2_id)
        self.assertEqual(rc, 0, f"删除 L2VM2 失败 rc={rc}: {out[-300:]}")
        self.l2_sandbox_ids.remove(vm2_id)

        self.logStep("E6、删除L2安卓沙箱虚拟机成功")
        self.assertEqual(self.android_sandbox_gone(vm2_id), True,
                         f"沙箱 {vm2_id} 销毁后仍在列表中")
