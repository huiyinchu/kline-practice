# -*- coding: utf-8 -*-
"""入口: python app.py → http://127.0.0.1:5002 (只听本机, 数据不出电脑)。"""
from practice_web import app

if __name__ == '__main__':
    app.run(host='127.0.0.1', port=5002, debug=False)
