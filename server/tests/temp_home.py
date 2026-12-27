"""测试一律用临时数据目录，别碰正式数据。要在导入 server/ 里任何模块之前先导入它。"""
import atexit
import os
import shutil
import sys
import tempfile

TMP = tempfile.mkdtemp()
os.environ["MEMOLOOP_HOME"] = TMP
atexit.register(shutil.rmtree, TMP, True)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
