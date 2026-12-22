# 项目目录
chdir = '/www/wwwroot/OA-Flask'

# 进程数 / 每进程线程数 / 超时 / 端口统一口径见 deploy_common.py
# （改这里之前先改那边，start.sh 与 Dockerfile 也从同一份取，避免三处漂移）
# config 文件由 gunicorn exec 执行，sys.path 不一定含本目录，先把自身目录插进去
import os as _os
import sys as _sys

_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import deploy_common as _d

workers = _d.WORKERS
threads = _d.THREADS
timeout = _d.TIMEOUT

#启动用户
user = 'www'

# 启动模式
worker_class = 'sync'

# 绑定的ip与端口
bind = '%s:%s' % (_d.BIND, _d.PORT)

# 设置进程文件目录（用于停止服务和重启服务，请勿删除）
pidfile = '/www/wwwroot/OA-Flask/gunicorn.pid'

# 设置访问日志和错误信息日志路径
accesslog = '/www/wwwlogs/python/OA-Flask/gunicorn_acess.log'
errorlog = '/www/wwwlogs/python/OA-Flask/gunicorn_error.log'

# 日志级别，这个日志级别指的是错误日志的级别，而访问日志的级别无法设置
# debug:调试级别，记录的信息最多；
# info:普通级别；
# warning:警告消息；
# error:错误消息；
# critical:严重错误消息；
loglevel = 'info'

# 自定义设置项请写到该处
# 最好以上面相同的格式 <注释 + 换行 + key = value> 进行书写，
# PS: gunicorn 的配置文件是python扩展形式，即".py"文件，需要注意遵从python语法，
# 如：loglevel的等级是字符串作为配置的，需要用引号包裹起来
