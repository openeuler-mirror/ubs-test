#!/usr/local/python
# -*- coding: utf-8 -*-

import re
import time
from pathlib import Path

import pytest

from libs.modules.ubsvirt.api.client import get_date_timestamp
from libs.modules.ubsvirt.basecase.kubernetes_basecase import KubernetesBaseCase


@pytest.mark.smoke
class TestContainerMemBorrow011(KubernetesBaseCase):
    """验证numa级内存监控服务生成水线告警.

    CaseNumber:
        test_container_mem_borrow_011
    RunLevel:
        Level 1
    EnvType:

    CaseName:
        验证numa级内存监控服务生成水线告警
    PreCondition:
        P1.环境中存在2个及以上节点
        P2.K8s/MXE功能正常无异常
        P3.环境中已部署pod和容器，容器limit设置numa可用小页内存（可通过配置大页数来构造对应小页内存大小）
    TestStep:
        S1.登录容器执行redis加压脚本，加压到92，kubectl get event -A
        S2.清除加压脚本，执行kubectl get event -A查看水线告警
    ExpectedResult:
        E1.存在host水线告警，水线压力92
        E2.存在host水线告警，水线压力<80
    Author:
        yangfan
    """

    def init_mem_borrow_params(self):
        """初始化内存借用测试参数"""
        self.pod_name = "pod-for-mem"
        self.filepath = "/tmp/memborrow"
        self.run_node_name = "worker1"
        self.key_word1 = "worker1"
        self.yaml_base_path = Path(__file__).parent.parent.parent.parent.parent / "resource" / "ubsvirt" / "yaml" / "test_container_mem_borrow_011"

    def setup_method(self):
        """测试前置设置"""
        self.init_mem_borrow_params()

        self.logStep("P1.环境中存在2个及以上节点")
        node_num = self.get_node_number()
        self.assertGreaterEqual(node_num, 2, "节点数不大于等于2")

        self.logStep("P2.K8s/MXE功能正常无异常")

        self.logStep("P3.环境中已部署pod和容器，容器limit设置numa可用小页内存")
        self.set_label_numa()
        self.create_dir("master", self.filepath)

        params = {
            "source_file": f"{self.yaml_base_path}/pod_config.yaml",
            "destination_file": f"{self.filepath}/pod_config.yaml"
        }
        self.upload_file("master", params)

        self.clear_huge_pages(self.node_dict.get('worker1'))
        self.delete_pod_by_name(self.pod_name)

        create_result = self.create_pod_by_name("pod_config.yaml")
        self.assertTrue(create_result, "创建测试pod失败")

    @pytest.mark.case_info(level='P1', type='Functional')
    def test_container_mem_borrow_011(self):
        """测试numa级内存监控服务生成水线告警"""
        self.logStep("S1.登录容器执行redis加压脚本，加压到92，kubectl get event -A")
        self.clear_drop_cache(self.run_node_name)
        self.set_watermark(75, 80, 85)
        numa_num = self.get_node_container_numa_affinity_by_name(self.run_node_name, self.pod_name)
        self.assertIn(numa_num, [0, 1, 2, 3], f"numa affinity is invalid, num is {numa_num}")
        self.config_hugepage_with_mem_hugepage(self.run_node_name, numa_num, 7.1 * 1024)
        time.sleep(10)
        self.start_redis_server(self.run_node_name)
        start_time = get_date_timestamp(self.node_dict[self.run_node_name])
        self.stress_redis()

        res_ratio = self.check_ratio_greater_num(start_time, self.run_node_name, 85, 600)
        self.assertTrue(res_ratio, "水线未超过借用水线")
        wait_time = 0
        borrow_flag = False
        while wait_time < 3:
            borrow_flag = self.get_matrix_agent_decision(start_time, self.run_node_name, "borrow mem from mxe success")
            if borrow_flag:
                break
            wait_time += 1

        self.assertTrue(borrow_flag, "borrow mem failed")
        time.sleep(10)
        res = self.master.run(
            {'command': [
                "kubectl get events -A   --field-selector involvedObject.kind=Node,involvedObject.name=worker1,reason=EscapeAlarm   --sort-by=.metadata.creationTimestamp   -o custom-columns='TIME:.metadata.creationTimestamp,NAMESPACE:.metadata.namespace,REASON:.reason,OBJECT:.involvedObject.name,MESSAGE:.message'   | grep 'mem borrow success' | tail -1"],
             'waitstr': '#'}).get(
            "stdout").replace("root@#>", "")

        self.logStep("E1.存在host水线告警，水线压力92")
        self.assertIn(self.key_word1, res, "host is not worker1")
        match = re.search(r"memory used ratio: (\d+\.\d+)%", res)
        flag = False
        ratio_num = 0
        if match:
            ratio_num = float(match.group(1))
            #物理机8g容器需要降低水线
            flag = (ratio_num >= 85.0)
        self.assertTrue(flag, f"memory used ratio is {ratio_num} lower than 85")

        self.logStep("S2.清除加压脚本，执行kubectl get event -A查看水线告警")
        self.delete_pod_by_name(self.pod_name)
        time.sleep(60)
        res = self.master.run(
            {'command': ['kubectl get event -A | grep "mem return success" | head -1'], 'waitstr': '#'}).get(
            "stdout").replace("root@#>", "")

        self.logStep("E2.存在host水线告警，水线压力<80")
        self.assertIn(self.key_word1, res, "host is not worker1")
        match = re.search(r"memory used ratio: (\d+\.\d+)%", res)
        flag = False
        if match:
            ratio_num = float(match.group(1))
            flag = (ratio_num < 80.0)
        self.assertTrue(flag, f"memory used ratio is {ratio_num} upper than 80")

    def teardown_method(self):
        """测试清理"""
        self.set_watermark(80, 85, 92)
        if self.get_pod_list_by_name(self.pod_name):
            self.delete_pod_by_name(self.pod_name)