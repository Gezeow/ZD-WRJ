"""PyInstaller 打包入口：实际入口函数为 `zdwrj.app.main:main`。

PyInstaller 6 的 spec 需要一个脚本文件作为起点，因此这里只做转发；真正的
启动顺序、单实例限制与界面逻辑都在 `zdwrj/app/main.py` 中。
"""

from zdwrj.app.main import main

if __name__ == "__main__":
    main()
