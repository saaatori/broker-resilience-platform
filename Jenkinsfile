// BRP 管线（M0 第 10 天骨架；day40 周整理补课：三端 lint+单测进管线——实施规划 §9/§11 既有要求）。
// M6 完整化时在此追加 docker build / compose 部署阶段（实施规划 §11）。
// 已知边界（记档）：
// - Go 集成测试在 Jenkins 静默跳过（无 PG/Redis；测试代码缺 BRP_TEST_DSN 即 skip）——单测仍全量；
// - agent 依赖经 uv export 哈希清单 + pypi.org 安装（清华镜像 403，不能按锁内地址下载，
//   也不提交换源重锁——AGENTS.md §9）；venv 放 workspace 跨构建复用（pip 按哈希清单
//   幂等安装、版本精确锁定——首次触发实测全绿，2026-11-27）。
pipeline {
    agent any
    options {
        timestamps()
        disableConcurrentBuilds()
    }
    environment {
        // Jenkins 服务进程的 PATH/GOENV 与登录用户不同：工具链路径经 BRP_TOOLCHAIN_PATH 注入
        // （Manage Jenkins → System → Global properties → Environment variables——本机路径
        // 不入公开仓库，AGENTS.md §10；清单备份见 docs/dev/开发环境参数与工程目录结构.md）
        PATH = "${env.PATH};${env.BRP_TOOLCHAIN_PATH ?: ''}"
        GOPROXY = 'https://goproxy.cn,direct'
    }
    stages {
        stage('checkout') {
            steps {
                script {
                    // 缺配置时报因不报果：不检查的话 PATH 会拼上空串，红在 go version 而非根因
                    if (!env.BRP_TOOLCHAIN_PATH?.trim()) {
                        error('BRP_TOOLCHAIN_PATH 未配置：Manage Jenkins → System → Global properties → Environment variables')
                    }
                }
                checkout scm
                bat 'go version' // 环境探针：PATH 注入是否生效第一时间可见
            }
        }
        stage('backend: golangci-lint') {
            steps {
                dir('backend') {
                    bat 'golangci-lint run ./...'
                }
            }
        }
        stage('backend: go test') {
            steps {
                dir('backend') {
                    bat 'go test ./...'
                }
            }
        }
        stage('agent: ruff') {
            steps {
                dir('agent') {
                    bat 'ruff check .'
                }
            }
        }
        stage('agent: pytest') {
            steps {
                // 离线导出锁内精确版本+哈希清单（含 dev 组：pytest/jsonschema），经 pypi.org 安装进一次性 venv
                bat 'uv export --project agent --frozen --offline --no-emit-project --no-header -o agent-req.txt'
                bat 'python -m venv agent-venv'
                bat 'agent-venv\\Scripts\\python -m pip install -q -i https://pypi.org/simple --require-hashes -r agent-req.txt'
                dir('agent') {
                    bat '..\\agent-venv\\Scripts\\python -m pytest tests -q'
                }
            }
        }
        stage('frontend: eslint') {
            steps {
                dir('frontend') {
                    bat 'npm ci --no-audit --no-fund'
                    bat 'npm run lint'
                }
            }
        }
    }
    post {
        failure {
            echo "BRP 管线失败：查看上方各阶段日志定位（常见：工具链 PATH、模块下载代理、npm 源可达性）"
        }
    }
}
