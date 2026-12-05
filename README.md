# 硬碟完全拷貝

<img src="docs/author.svg" alt="作者：ArchieKUO v1.0.1">

從 USB 開機，把 Windows 開機碟（C:）完整複製到另一顆硬碟。複製完把新碟換上去，就能直接開機。

**來源碟從頭到尾只讀不寫**：所有切割、格式化、擴大都只發生在目標碟上。

---

## 怎麼用

### 1. 下載 ISO
到 [Releases](../../releases) 下載 `archie-clone-版本.iso`。

### 2. 做成開機 USB（二選一）

| 做法 | 步驟 | 說明 |
|---|---|---|
| **Ventoy** | 先用 Ventoy 把 USB 裝成開機碟（只做一次），之後把 ISO **直接複製**進 USB | 一支 USB 可放多個 ISO；改版只要換檔案 |
| **Rufus / balenaEtcher** | 把 ISO 寫入 USB（Rufus 請選 **DD 模式**） | 最單純；安全開機（Secure Boot）不用另外設定 |

USB 至少 2 GB，製作時會清除 USB 上的資料。

### 3. 開機
1. 先在 Windows **完整關機**：按住 **Shift** 再按「關機」，或在電源選項關閉「快速啟動」。
2. 插上 USB，開機時按開機選單鍵（常見的是 F12、F11、F8、Esc），選 USB。
3. 開機選單出現時按 Enter，程式會自動開啟。

### 4. 操作
↑↓ 選擇　Enter 確定　Esc 返回　Tab 切換區塊

| 步驟 | 畫面 |
|---|---|
| 1. 選來源碟 | ![](docs/screens/1-source.png) |
| 2. 選目標碟與複製方式 | ![](docs/screens/2-target.png) |
| 3. 確認（輸入目標序號末 4 碼） | ![](docs/screens/3-confirm.png) |
| 4. 複製中 | ![](docs/screens/4-progress.png) |
| 5. 完成 | ![](docs/screens/5-done.png) |

> 截圖來自 GitHub Actions 的自動開機測試：以 QEMU（UEFI + Secure Boot）從 ISO 開機，用按鍵操作跑完整個複製流程。

### 5. 換碟
1. 關機。
2. 若目標碟裝在 USB 外接盒裡，請拆出裝進電腦內部。
3. **舊碟拆掉或先拔線**：兩顆 GUID 相同的碟同時接著，Windows 會把其中一顆設成離線。
4. BIOS 的 SATA 模式（AHCI / RAID）保持不變，用新碟開機。
5. **舊碟先收好當備份**。確認新碟用起來都正常之前，不要把舊碟接回同一台電腦：Windows 會把其中一顆設成「離線」，若在磁碟管理把它改成「線上」，Windows 會修改那顆碟的識別碼，舊碟可能就無法再開機。

---

## 複製方式

| 方式 | 條件 | 相同程度 |
|---|---|---|
| 1. 整碟磁區複製 | 目標碟 ≥ 來源整顆碟 | **A 位元相同** |
| 2. 已用區塊複製後擴大 C:（預設） | 目標碟 ≥ 來源 C: 分割區 | **B 檔案系統相同** |
| 3. 檔案層級複製 | 目標碟 < 來源 C: 分割區（限 GPT／UEFI） | **C 檔案內容相同**，需另外同意 |

- **A 位元相同**：每個磁區都一樣。目標較大時，只有 GPT 表頭和碟大小欄位不同。
- **B 檔案系統相同**：NTFS 內部完全一樣（檔案編號、還原點、磁碟區序號），C: 擴大到目標碟大小。擴大後第一次開機 Windows 可能會先做一次磁碟檢查，屬正常現象。
- **C 檔案內容相同**：所有檔案、權限、屬性、時間都一樣，但系統還原點會遺失，Windows 搜尋索引會重建，EFS 加密檔可能無法複製。

## 安全機制

1. 程式一開機就把所有沒在使用的碟設成**核心層級唯讀**（`blockdev --setro`），只有按下最後確認後才解除**目標碟**的唯讀。
2. 每個寫入動作前都檢查裝置屬於目標碟，屬於來源碟一律拒絕。
3. 來源不是乾淨狀態（休眠、快速啟動、沒正常關機）時**拒絕複製**，請你回 Windows 完整關機。程式不會去「修復」來源。
4. 目標清單自動排除來源碟和開機 USB；開始前要輸入目標序號末 4 碼（沒有序號時輸入 `ERASE`）。
5. 複製完以唯讀方式驗證：方式 1 比對整碟雜湊；方式 2 依 NTFS 使用中的叢集逐一比對；方式 3 逐檔比對內容。
6. 中途中止或失敗時，清除目標碟的分割表，避免誤用未完成的碟。

## 會偵測並提醒的情況

- 磁區大小不同（512 B / 4K）：拒絕，常見原因是 USB 外接盒
- USB 2.0 連線、外接盒自帶硬體加密（WD My Book / My Passport）、一體式外接碟
- 來源 Windows 沒有 NVMe 驅動（Windows 7）而目標是 NVMe
- 分割區沒有對齊 1 MB 的舊系統
- 讀取壞軌：重試後仍讀不到就以 0 填補並記錄位置，複製繼續

## 不支援（會拒絕並說明原因）

硬體 RAID、Intel RST RAID、Windows 動態磁碟、儲存空間（Storage Spaces）、BitLocker（請先解密）、MBR 延伸分割區、直接從 USB 碟開 Windows。

## 紀錄檔

紀錄檔存在記憶體（`/tmp/archie-clone/`），**絕不會寫到來源碟**。完成畫面按 **S** 可存到其他碟（例如 Ventoy 隨身碟或另一支隨身碟）。

---

## 開發

```
src/archieclone/
  disks.py    硬碟偵測、連接方式、相容性
  safety.py   唯讀鎖與寫入檢查
  ntfs.py     NTFS 狀態、使用量、開機磁區
  plan.py     複製方式與目標分割規劃
  engine.py   複製、驗證、擴大
  tui.py      文字介面
  cli.py      命令列模式
iso/          開機 ISO 打包（Debian Live）
tests/        虛擬磁碟整合測試
```

測試（需要 root）：

```bash
sudo bash tests/run_tests.sh     # 30 項：三種方式、MBR、4K、休眠、安全檢查，來源必須完全不變
sudo bash tests/boot_tests.sh    # 複製後拆掉來源、只用新碟開機（UEFI），含對照組
```

`boot_tests.sh` 在模擬碟的 EFI 分割區放一個測試開機程式，它像 Windows 開機管理員一樣用分割區 GUID 找 Windows 分割區並讀取檔案，用來證明複製出的碟換上去就能開機。

命令列模式：

```bash
sudo archie-clone list
sudo archie-clone plan /dev/nvme0n1 /dev/sda
sudo archie-clone clone /dev/nvme0n1 /dev/sda --method 2 --confirm 91C2
```

推送 `v*` 標籤後，GitHub Actions 會自動測試、打包 ISO 並發佈到 Releases。

<img src="docs/author.svg" alt="作者：ArchieKUO v1.0.1">
