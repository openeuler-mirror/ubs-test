#!/usr/local/python
# -*- coding: utf-8 -*-
'''
用例说明：
1. L1镜像部署时已经备好，/root目录下自带pvm代码，ko在/root/pvm/arch/arm64/kvm/kvm-pvm.ko
'''

import time

import pytest

from libs.modules.pvm.basecase.pvm_basecase import PvmBaseCase

class TestPVML2AndroidVm03(PvmBaseCase):
    """验证L2层安卓沙箱虚拟机快照功能正常

    CaseNumber:
        test_pvm_L2_android_vm_03
    RunLevel:
        Level P1
    EnvType:

    CaseName:
        验证L2层安卓沙箱虚拟机快照功能正常
    PreCondition:
        P1、完成L1虚拟机的安装部署，功能正常
        P2、在L1虚拟机中安装PVM的ko文件
        P3、准备好L2层安卓虚拟机镜像
        P4、部署完成Android world
    TestStep:
        S1、在L1虚拟机中启动L2虚拟机
        S2、创建文件并保存文件，保存快照1，修改文件内容
        S3、删除L2虚拟机，使用快照1恢复虚拟机
        S4、快照恢复后时钟验证，记录恢复前后安卓虚拟机guest的时间，验证时间不倒退不冻结
        S5、产生快照2，再次修改文件，然后使用新快照2回滚
        S6、查看并删除快照
        S7、删除二层虚拟机
    ExpectedResult:
        E1、可以成功启动L2虚拟机，内核加载成功，日志记录相关信息
        E2、创建文件成功，快照1保存成功
        E3、删除虚拟机后恢复的虚拟机文件内容为快照产生之前的内容
        E4、快照1恢复后安卓虚拟机guest时间正常前进（不倒退/不冻结），定时器继续运行
        E5、成功回滚到快照2产生之前的状态
        E6、快照删除成功
        E7、删除虚拟机成功1
    Author:
        handongkang
    """

    # ===== 前置资源路径 =====
    PVM_KO = "/root/pvm/arch/arm64/kvm/kvm-pvm.ko"  # L1镜像自带 pvm 代码及 ko
    SNAP_FILE = "/sdcard/snap_test.txt"             # 快照验证用文件（guest 内路径）

    # ===== 用例级状态（此处声明默认值；P3/test 经 self 赋值，teardown 读取）=====
    l2_template_alias = None  # L2 安卓镜像模板别名（P3 获取，S1 使用）
    l2_sandbox_ids = []       # 本用例创建的沙箱 ID 列表（teardown 兜底清理用）
    # 注意：可变对象。使用约定：先整体赋值（self.l2_sandbox_ids = [...]），
    # 再 append/remove —— 在整体赋值前直接增删会改到类属性本身，跨用例污染。
    l2_sandbox_ip = None      # 当前操作的沙箱 IP（adb 用）
    snapshot_ids = []         # 本用例创建的快照 ID 列表（teardown 兜底清理用）
    # 使用约定同上：先整体赋值，再增删。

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
        """测试清理：兜底销毁残留沙箱、删除残留快照，并释放 L1 console 会话"""
        try:
            for sid in list(self.l2_sandbox_ids):
                if not self.android_sandbox_gone(sid):
                    self.android_sandbox_destroy(sid)
                    self.l2_sandbox_ids.remove(sid)
                    self.logInfo(f"teardown 已兜底销毁沙箱 {sid}")
            for snap in list(self.snapshot_ids):
                self.android_snapshot_delete(snap)
                self.snapshot_ids.remove(snap)
                self.logInfo(f"teardown 已兜底删除快照 {snap}")
        except Exception as e:
            self.logWarn(f"teardown 兜底清理失败（可能 console 已断开）: {e}")
        finally:
            self.release_l1_console()

    @pytest.mark.case_info(level='P1', type='Functional')
    def test_pvm_L2_android_vm_03(self):
        """测试L2层安卓沙箱虚拟机快照功能正常"""

        self.logStep("S1、在L1虚拟机中启动L2虚拟机")
        self.l2_sandbox_ids = []
        self.snapshot_ids = []
        baseline = [r[0] for r in self.android_sandbox_list()]
        rc, out = self.create_android_sandbox(self.l2_template_alias)
        self.assertEqual(rc, 0, f"创建 L2 沙箱失败 rc={rc}: {out[-300:]}")
        # 创建为异步受理：轮询等待新建沙箱出现在列表并进入 running
        vm_a_id, vm_a_ip = self.get_new_android_sandbox(
            known_ids=baseline, status='running', timeout=120)
        self.assertNotEqual(vm_a_id, '', "沙箱创建后 120s 内未查询到 running 状态的沙箱")
        self.l2_sandbox_ids.append(vm_a_id)
        self.l2_sandbox_ip = vm_a_ip
        self.android_wait_boot(vm_a_ip)
        # 内核日志验证：L1 dmesg 应有 pvm/kvm 相关记录
        # （grep -c 只输出匹配计数行，rc=0 即有匹配，断言不被命令回显满足）
        rc, out = self.console_exec('dmesg | grep -icE "pvm|kvm"')
        self.assertEqual(rc, 0, "L1 dmesg 中未找到 pvm/kvm 相关内核日志")

        self.logStep("E1、可以成功启动L2虚拟机，内核加载成功，日志记录相关信息")

        self.logStep("S2、创建文件并保存文件，保存快照1，修改文件内容")
        adb_a = f'adb -s {vm_a_ip}:{self.ANDROID_ADB_PORT}'
        # 写入 content_v1（断言 rc）
        rc, out = self.console_exec(
            f'{adb_a} shell "echo content_v1 > {self.SNAP_FILE}"')
        self.assertEqual(rc, 0, f"创建文件失败: {out[-300:]}")
        # 单独 cat 读回校验（cat 命令回显不含内容字面量，断言可证伪）
        rc, out = self.console_exec(f'{adb_a} shell "cat {self.SNAP_FILE}"')
        self.assertIn('content_v1', out, f"读回文件内容不符: {out[-300:]}")
        t_snap = self.android_guest_time(vm_a_ip)  # 快照前 guest 时间（S4 对比用）
        self.assertGreaterEqual(t_snap, 0, f"读取 guest 时间失败: {t_snap}")
        snap1 = self.android_snapshot_create(vm_a_id, 'pvm03-snap-v1')
        self.assertNotEqual(snap1, '', "快照1 创建失败")
        self.snapshot_ids = [snap1]
        # 修改文件内容为 content_v2（使其与快照1 时刻不同，断言 rc）
        rc, out = self.console_exec(
            f'{adb_a} shell "echo content_v2 > {self.SNAP_FILE}"')
        self.assertEqual(rc, 0, f"修改文件内容失败: {out[-300:]}")

        self.logStep("E2、创建文件成功，快照1保存成功")

        self.logStep("S3、删除L2虚拟机，使用快照1恢复虚拟机")
        rc, out = self.android_sandbox_destroy(vm_a_id)
        self.assertEqual(rc, 0, f"删除沙箱 {vm_a_id} 失败 rc={rc}: {out[-300:]}")
        self.assertEqual(self.android_sandbox_gone(vm_a_id), True,
                         f"沙箱 {vm_a_id} 删除后仍在列表中")
        self.l2_sandbox_ids = []  # A 已删除，登记清空；派生沙箱 B 出现后再登记
        rc, out = self.android_sandbox_create_from_snapshot(snap1)
        self.assertEqual(rc, 0, f"从快照1派生沙箱失败 rc={rc}: {out[-300:]}")
        vm_b_id, vm_b_ip = self.get_new_android_sandbox(
            known_ids={vm_a_id}, status='running', timeout=120)
        self.assertNotEqual(vm_b_id, '', "快照恢复后未查询到新沙箱")
        self.l2_sandbox_ids.append(vm_b_id)
        self.l2_sandbox_ip = vm_b_ip
        self.android_wait_boot(vm_b_ip)

        self.logStep("E3、删除虚拟机后恢复的虚拟机文件内容为快照产生之前的内容")
        adb_b = f'adb -s {vm_b_ip}:{self.ANDROID_ADB_PORT}'
        rc, out = self.console_exec(f'{adb_b} shell "cat {self.SNAP_FILE}"')
        self.assertIn('content_v1', out,
                      f"恢复后文件内容不是快照1时刻的 content_v1: {out[-300:]}")

        self.logStep("S4、快照恢复后时钟验证，记录恢复前后安卓虚拟机guest的时间，验证时间不倒退不冻结")
        t_recover = self.android_guest_time(vm_b_ip)  # 恢复后 guest 时间
        self.assertGreaterEqual(t_recover, 0, f"读取 guest 时间失败: {t_recover}")
        self.assertGreaterEqual(t_recover, t_snap,
                                f"恢复后 guest 时间倒退: 快照前={t_snap}, 恢复后={t_recover}")
        time.sleep(6)
        t1 = self.android_guest_time(vm_b_ip)
        time.sleep(6)
        t2 = self.android_guest_time(vm_b_ip)
        self.assertGreater(t1, t_recover,
                           f"guest 时间未前进: 恢复后={t_recover}, 6s后={t1}（疑似冻结）")
        self.assertGreater(t2, t1,
                           f"guest 时间未持续前进: t1={t1}, t2={t2}（疑似冻结）")
        self.assertGreaterEqual(t2 - t_recover, 8,
                                f"12s 真实间隔内 guest 仅前进 {t2 - t_recover}s，疑似冻结/减速")

        self.logStep("E4、快照1恢复后安卓虚拟机guest时间正常前进（不倒退/不冻结），定时器继续运行")

        self.logStep("S5、产生快照2，再次修改文件，然后使用新快照2回滚")
        snap2 = self.android_snapshot_create(vm_b_id, 'pvm03-snap-v2')
        self.assertNotEqual(snap2, '', "快照2 创建失败")
        self.snapshot_ids = [snap1, snap2]
        # 修改文件内容为 content_v3（断言 rc；回滚生效后才变回 content_v1）
        rc, out = self.console_exec(
            f'{adb_b} shell "echo content_v3 > {self.SNAP_FILE}"')
        self.assertEqual(rc, 0, f"修改文件内容失败: {out[-300:]}")
        rc, out = self.console_exec(f'{adb_b} shell "cat {self.SNAP_FILE}"')
        self.assertIn('content_v3', out,
                      f"回滚前文件应为 content_v3（否则无法证明回滚生效）: {out[-300:]}")
        self.android_snapshot_rollback(vm_b_id, snap2)
        self.android_wait_boot(vm_b_ip)

        self.logStep("E5、成功回滚到快照2产生之前的状态")
        rc, out = self.console_exec(f'{adb_b} shell "cat {self.SNAP_FILE}"')
        self.assertIn('content_v1', out,
                      f"回滚后文件内容不是快照2时刻的 content_v1: {out[-300:]}")

        self.logStep("S6、查看并删除快照")
        # 删除快照1 前先销毁由它派生的沙箱（snapshot-delete 的前置条件：
        # 不能删除仍有沙箱依赖的快照）
        rc, out = self.android_sandbox_destroy(vm_b_id)
        self.assertEqual(rc, 0, f"删除沙箱 {vm_b_id} 失败 rc={rc}: {out[-300:]}")
        self.l2_sandbox_ids.remove(vm_b_id)
        snaps = self.android_snapshot_list()
        self.assertIn(snap1, snaps, f"快照列表中未找到快照1 {snap1}: {snaps}")
        self.assertIn(snap2, snaps, f"快照列表中未找到快照2 {snap2}: {snaps}")
        self.android_snapshot_delete(snap1)
        self.android_snapshot_delete(snap2)
        self.snapshot_ids = []
        snaps = self.android_snapshot_list()
        self.assertNotIn(snap1, snaps, f"快照 {snap1} 删除后仍在列表中")
        self.assertNotIn(snap2, snaps, f"快照 {snap2} 删除后仍在列表中")

        self.logStep("E6、快照删除成功")

        self.logStep("S7、删除二层虚拟机")
        # 沙箱已随 S6 的快照删除前置一并销毁，此处确认其已从列表消失
        self.l2_sandbox_ids = []
        self.assertEqual(self.android_sandbox_gone(vm_b_id), True,
                         f"沙箱 {vm_b_id} 删除后仍在列表中")

        self.logStep("E7、删除虚拟机成功")
