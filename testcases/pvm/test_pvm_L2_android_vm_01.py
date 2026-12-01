#!/usr/local/python
# -*- coding: utf-8 -*-
'''
用例说明：
1. L1镜像部署时已经备好，/root目录下自带pvm代码，ko在/root/pvm/arch/arm64/kvm/kvm-pvm.ko
'''

import pytest

from libs.modules.pvm.basecase.pvm_basecase import PvmBaseCase

class TestPVML2AndroidVm01(PvmBaseCase):
    """验证L2层安卓沙箱可以正常启动关闭重启

    CaseNumber:
        test_pvm_L2_android_vm_01
    RunLevel:
        Level P0
    EnvType:

    CaseName:
        验证L2层安卓沙箱可以正常启动关闭重启
    PreCondition:
        P1、完成L1虚拟机的安装部署，功能正常
        P2、在L1虚拟机中安装PVM的ko文件
        P3、准备好L2层安卓虚拟机镜像
        P4、部署完成Android world
    TestStep:
        S1、在L1虚拟机中启动L2安卓沙箱虚拟机，初始化环境图形UI渲染正常
        S2、通过Android world，在L2虚拟机打开某应用（可以使用ADB命令操作），并运行退出
        S3、打开一个应用进程后，暂停后重启L2虚拟机
        S4、删除L2虚拟机
    ExpectedResult:
        E1、可以成功启动L2安卓沙箱虚拟机，安卓系统加载成功
        E2、功能正常
        E3、重启虚拟机成功，之前打开的app进程恢复，仍然存在
        E4、删除L2安卓沙箱虚拟机成功
    Author:
        handongkang
    """

    # ===== 前置资源路径 =====
    PVM_KO = "/root/pvm/arch/arm64/kvm/kvm-pvm.ko"  # L1镜像自带 pvm 代码及 ko

    # ===== 用例级状态（此处声明默认值；P3/test 经 self 赋值，teardown 读取）=====
    l2_template_id = None  # L2 安卓镜像模板别名（P3 获取，S1 使用）
    l2_sandbox_id = None   # 本用例创建的沙箱 ID（teardown 兜底清理用）
    l2_sandbox_ip = None   # 沙箱 IP（adb 连接用）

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
        self.l2_template_id = self.get_latest_android_template()

        # P4、部署完成Android world
        self.logStep("P4、部署完成Android world")
        self.assertNotEqual(self.l2_template_id, '',
                            "未取到可用的 L2 安卓模板（返回空值）")


    def teardown_method(self):
        """测试清理：兜底销毁本用例创建的沙箱，并释放 L1 console 会话"""
        sid = self.l2_sandbox_id
        try:
            if sid and not self.android_sandbox_gone(sid):
                self.android_sandbox_destroy(sid)
                self.logInfo(f"teardown 已兜底销毁沙箱 {sid}")
        except Exception as e:
            self.logWarn(f"teardown 兜底销毁沙箱 {sid} 失败（可能 console 已断开）: {e}")
        finally:
            self.release_l1_console()


    @pytest.mark.case_info(level='P0', type='Functional')
    def test_pvm_L2_android_vm_01(self):
        """测试L2层安卓沙箱可以正常启动关闭重启"""

        self.logStep("S1、在L1虚拟机中启动L2安卓沙箱虚拟机，初始化环境图形UI渲染正常")
        # 记录创建前沙箱基线，避免环境中遗留沙箱干扰新沙箱定位
        baseline = [r[0] for r in self.android_sandbox_list()]
        rc, out = self.create_android_sandbox(self.l2_template_id)
        self.assertEqual(rc, 0, f"sandbox-create 创建沙箱失败 rc={rc}: {out[-300:]}")
        # 创建为异步受理：轮询等待新建沙箱出现在列表并进入 running
        self.l2_sandbox_id, self.l2_sandbox_ip = self.get_new_android_sandbox(
            known_ids=baseline, status='running', timeout=120)
        self.assertNotEqual(self.l2_sandbox_id, '',
                            "沙箱创建后 120s 内未查询到新建的 running 状态沙箱")
        self.android_wait_boot(self.l2_sandbox_ip)

        self.logStep("E1、可以成功启动L2安卓沙箱虚拟机，安卓系统加载成功")

        self.logStep("S2、通过Android world，在L2虚拟机打开某应用（可以使用ADB命令操作），并运行退出")
        adb = f'adb -s {self.l2_sandbox_ip}:{self.ANDROID_ADB_PORT}'
        rc, out = self.console_exec(
            f'{adb} shell "am start -W -n com.example.androidworld/.MainActivity"')
        self.assertIn('Status: ok', out,
                      f"am start 启动 androidworld 应用失败: {out[-300:]}")

        self.logStep("E2、功能正常")
        rc, out = self.console_exec(
            f'{adb} shell "ps -A -o USER,PID,NAME | grep androidworld"')
        self.assertIn('com.example.androidworld', out, "应用启动后进程未运行")

        self.logStep("S3、打开一个应用进程后，暂停后重启L2虚拟机")
        self.assertEqual(self.android_sandbox_status(self.l2_sandbox_id), 'running',
                         f"暂停前沙箱 {self.l2_sandbox_id} 状态不是 running")
        self.android_sandbox_pause(self.l2_sandbox_id)
        self.android_sandbox_resume(self.l2_sandbox_id)
        # 暂停/唤醒后 adb TCP 连接可能失效，重连一次防 flaky
        self.console_exec(
            f'adb connect {self.l2_sandbox_ip}:{self.ANDROID_ADB_PORT}', timeout=30)

        self.logStep("E3、重启虚拟机成功，之前打开的app进程恢复，仍然存在")
        rc, out = self.console_exec(
            f'{adb} shell "ps -A -o USER,PID,NAME | grep androidworld"')
        self.assertIn('com.example.androidworld', out,
                      f"暂停重启后应用进程未恢复（PID 可变，进程名需存在）: {out[-300:]}")

        self.logStep("S4、删除L2虚拟机")
        rc, out = self.android_sandbox_destroy(self.l2_sandbox_id)
        self.assertEqual(rc, 0, f"sandbox-destroy 删除沙箱失败 rc={rc}: {out[-300:]}")

        self.logStep("E4、删除L2安卓沙箱虚拟机成功")
        self.assertEqual(self.android_sandbox_gone(self.l2_sandbox_id), True,
                         f"沙箱 {self.l2_sandbox_id} 销毁后仍在列表中")
