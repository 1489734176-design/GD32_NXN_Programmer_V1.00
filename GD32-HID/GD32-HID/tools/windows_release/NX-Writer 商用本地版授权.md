# NX Writer 商用本地版：授权与交付（销售方内部）

| 构建角色 | 可用功能 | 交付边界 |
| --- | --- | --- |
| `full`，工位完整版 | 本地下载、远程发布及授权工位维护 | 内含原有机群的封装密钥。只在受控工位使用，不给客户。 |
| `customer`，NX-Image-Client | 按提取码领取镜像和升级包 | 不含密钥，不签发许可证，也不提供打开本地 BIN/HEX 下载。 |
| `commercial`，商用本地版 NX-Writer | 打开 BIN/HEX、配置 OPT、加密下载到镜像号 | 不含原有机群密钥、签发私钥、服务发布或工位维护功能；需要自己的配对批次和离线许可证。 |

## 客户激活与分批配对

1. 在商用版本的激活窗口使用「生成配对引导」，输入由出厂目标 `DAPlink` 构建的未配对 `DAPlink.template.bin`，或者用「恢复配对备份」导入**自己已有的独立配对引导**。不要提供带原有机群密钥的配对引导。未配对模板不能直接用于上板。生成的新配对引导包含客户的独立密钥，须走受控交付与备份，不发给第三方、不放在 EXE 或镜像包里。
2. 由授权工位按[烧录器出厂配置](../烧录器出厂配置.md)使用该批配对引导和新版主程序初始化专用烧录器、打开烧录器主控读保护并完成外置存储初始化。如需该批的初始化工具，工位可用 `build.py --role full --stage-only --reuse-bootloader <该批配对引导>` 构建，专供工位使用，不能交客户。商用本地版不提供擦除入口。不要在仍使用的旧板上直接重新配对；旧批次密文在新批次不可用，切换前要保留原始固件与资料。
3. 客户发来激活页上的**机器码和批次码**即可。销售方签发 `.nxlic` 交客户导入，关闭并重新启动即可离线使用。不传递配对密钥；激活不联网。既有许可证依赖同一 Windows 安装与同一批次。更换电脑、重装系统或更换批次时，根据实际情况重新签发。备份的是自己的配对引导，不是把 Windows DPAPI 缓存复制到别的电脑。

## 正式构建和签发

以下命令在 `tools` 目录中使用 PowerShell，`X:\NX-Signing\` 代表销售方自行管理且不进代码仓库的受控签发目录。仅在正式发布时建立真实信任根。不要沿用预览、自动测试或其他产品的私钥。先确认构建环境中 PyQt5、Qt 及其他依赖的分发合规：当前开发环境中的 PyQt5 声明为 GPL v3；闭源交付需要相应商用许可，或换用满足分发要求的实现。

```powershell
# 在受控签发工位一次性生成。OpenSSL 会交互式提示私钥密码。
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -aes-256-cbc -out X:\NX-Signing\nx-license-private.pem
openssl pkey -in X:\NX-Signing\nx-license-private.pem -pubout -out X:\NX-Signing\nx-license-public.pem

$python = '.\.venv\Scripts\python.exe'
$issuer = '.\windows_release\issue_license.py'
# 只用于当前构建机的冒烟测试，另建目录，不交客户。
$machine = & $python $issuer machine-code
$fleet = & $python $issuer smoke-key --output X:\NX-Signing\build-test.key
& $python $issuer issue --private-key X:\NX-Signing\nx-license-private.pem --public-key X:\NX-Signing\nx-license-public.pem --machine $machine --fleet $fleet --output X:\NX-Signing\build-test.nxlic
& $python .\windows_release\build.py --role commercial --stage-only --license-public-key X:\NX-Signing\nx-license-public.pem --smoke-fleet-key X:\NX-Signing\build-test.key --smoke-license X:\NX-Signing\build-test.nxlic
```

`issue_license.py issue` 的 `--machine` / `--fleet` 换成客户的码即可签发客户许可证，`--expires YYYY-MM-DD` 可指定有效期（UTC），省略为长期。签发私钥加密保管、离线备份，密码不要写进命令行或打包流程。构建机只需要公钥和测试材料，归档检查会核对公钥并拒绝签发工具、私钥文件、配对引导、签名许可证或其他私有资产。正式交付只用通过验收的商业构建；不要把测试 `.nxlic`、测试批次或工位完整版放入交付包。预览 EXE 用单独的测试公钥，不能用于签发、验收真实客户许可证，也不能作为商业发布包。

**保护边界：** 设备收取的程序、算法和 OPT 仍是 NXS4 密文；Windows DPAPI 保护客户配对密钥的本地缓存，许可证由 RSA-3072-PSS 签发，EXE 仅含验证公钥。这防止把原版 EXE 和授权文件直接复制到另一台电脑使用，但不是给 EXE 代码加密，也不保证无法逆向或修改客户端。期限使用 Windows 系统时间，离线没有即刻吊销。真实商业版仍需针对隔离批次做出厂与烧录验收。
