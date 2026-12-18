# Bot Discord HIGH dan MEDIUM untuk GCP Auto

Bot membaca pesan baru di channel Discord HIGH dan MEDIUM. **ID channel menentukan paket RZR GameCP.** Untuk MEDIUM, kirim `Nick : VANGUARD`, `Nick VANGUARD`, `Nickname = VANGUARD`, atau `IGN - VANGUARD`.

## Format klaim HIGH Warden

Kirim satu nickname per pesan di channel HIGH. Contoh pesan untuk pemain:

```text
Nick : erzaa
Mask : ranger
Booster : avo
Shield : subshield
Free Ramen 7Day
Free Gene Atk/Deff/HP 3%
```

Empat baris pertama wajib dan boleh ditulis dalam urutan apa pun. Kapitalisasi dan spasi ekstra diterima. Dua baris bonus boleh disertakan sesuai kebiasaan pemain. Form Warden memasukkan Ramen 7 hari, Generator Attack dan Defense 3%, serta Generator HP Grade 3 sebagai item tetap.

| Kolom | Pilihan yang bisa diketik |
|---|---|
| **Mask** | `warrior` / `wr`, `ranger`, `force` / `mage` untuk Bellato dan Cora, atau `launcher` / `LC` untuk Accretia |
| **Booster** | `defense` / `def` atau `avoid` / `avo` |
| **Shield** | `warrior` / `shield+7` untuk Celestial Shield +7/7 Favor, atau `ranger` / `sub` / `subshield` / `sub-shield` / `sub shield` / `shield avo` / `shield ranger` / `hindaran` untuk Celestial SubShield |

Bot membalas pesan baru dengan petunjuk jika ada kolom yang salah atau belum diisi. Kirim ulang pesan yang sudah diperbaiki. Extension membaca race dari form karakter di GameCP dan hanya melakukan insert jika setiap pilihan cocok dengan satu opsi aktif.

Admin menjalankan monitor HIGH, MEDIUM, atau keduanya pada GCP Auto Railway. Dua atau tiga admin bisa menjalankan monitor bersamaan. Setiap pekerjaan dikunci di SQLite sebelum diproses. Selama pekerjaan masih aktif, pesan untuk nickname dan paket yang sama mengikuti satu hasil jika pilihan itemnya sama. Jika pilihan HIGH berbeda, bot meminta pemain memeriksa klaim aktif bersama GM. ✅ berarti GameCP mengonfirmasi insert atau paket sudah diterima. ❌ berarti klaim ditolak, hasilnya gagal, atau syarat paket belum terpenuhi. Emoji dipasang pada pesan asli player setelah hasil tersimpan.

## Deploy dari GitHub ke Railway

1. Upload **isi folder ini** ke root repo GitHub, termasuk `.python-version` dan `railway.toml`. Kalau folder ini berada di dalam repo yang lebih besar, atur **Root Directory** service ke `/nickname-bot` dan **Config File Path** ke `/nickname-bot/railway.toml`.
2. Buat aplikasi bot di Discord Developer Portal. Aktifkan **Message Content Intent**. Invite bot ke server, lalu beri akses **View Channel**, **Read Message History**, dan **Add Reactions** pada setiap channel pengajuan. Beri juga **Send Messages** di channel HIGH agar bot bisa membalas format yang perlu diperbaiki. Untuk pengajuan dalam thread, gunakan **Send Messages in Threads**.
3. Di Railway, pilih **Deploy from GitHub repo**. Tambahkan **Volume** ke service bot, mount di `/data`, dan jalankan **satu replica**. Kalau deploy pertama terlanjur berjalan sebelum volume dipasang, redeploy setelah pemasangan volume.
4. Masukkan variabel berikut di Railway. Buat secret baru, misalnya dengan `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Simpan token dan secret hanya di Railway dan pengaturan yang sesuai.

   | Variable | Nilai |
   |---|---|
   | `DISCORD_TOKEN` | Token bot baru dari Discord Developer Portal. |
   | `DISCORD_MEDIUM_CHANNEL_ID` | ID channel untuk paket MEDIUM. |
   | `DISCORD_HIGH_CHANNEL_ID` | ID channel untuk paket HIGH. Gunakan ID yang berbeda dari MEDIUM. |
   | `GCP_QUEUE_SECRET` | Secret acak minimal 32 karakter. Semua admin memasukkan nilai yang sama pada extension. |
   | `GAMECP_HOST` | Host RZR tujuan, misalnya `nama-server.gamecp.net`, tanpa `https://`. |
   | `HIGH_ITEM_SELECTIONS` | Preset opsional untuk job HIGH lama yang sudah terlanjur masuk antrean sebelum bot 1.2.0. |
   | `MAX_CLAIM` | Maksimal klaim per ID Discord, dihitung gabungan HIGH dan MEDIUM. Default `1`. |
   | `ADMIN_IDS` | ID user Discord yang boleh mereset kuota, dipisah koma. Contoh `123456789012345678,234567890123456789`. |

   Pakai Developer Mode Discord untuk menyalin ID channel. Satu channel saja boleh disetel jika hanya satu paket yang dipakai. Jika sebelumnya sudah memakai `DISCORD_CHANNEL_ID`, bot masih membacanya sebagai MEDIUM selama `DISCORD_MEDIUM_CHANNEL_ID` kosong. Antrean MEDIUM lama otomatis ikut dibaca setelah upgrade.

   Klaim HIGH baru mengambil pilihan dari pesan Discord. Untuk antrean baru, biarkan `HIGH_ITEM_SELECTIONS` kosong atau `{}`.

5. Buka **Settings → Networking → Public Networking → Generate Domain** untuk mendapatkan `https://nama-service.up.railway.app`. Railway memasok `PORT` secara otomatis. Buka `/health` pada domain tersebut dan cek `{"discord_ready":true}`.

Railway Free punya kredit bulanan. Bila kredit habis, service berhenti sampai siklus berikutnya atau sampai plan dinaikkan. [Railway Free](https://docs.railway.com/pricing/free-plan) · [Railway Volumes](https://docs.railway.com/volumes)

## Setup GCP Auto untuk setiap admin

1. Ambil folder [`gcp-auto-extension`](gcp-auto-extension) atau arsip [`GCPAUTO.zip`](gcp-auto-extension/GCPAUTO.zip) dari workspace. Di `chrome://extensions`, aktifkan **Developer mode**, pilih **Load unpacked**, lalu pilih folder extension. Nama yang tampil **GCP Auto Railway**. Gunakan bot **1.2.0** dan extension **1.4.0** untuk HIGH dengan pilihan per klaim.
2. Login ke GameCP di browser tersebut. Di Settings extension, isi **Queue Secret** dari `GCP_QUEUE_SECRET`, **Server URL** dari Railway, dan **Domain GameCP** yang sama dengan `GAMECP_HOST`.
3. Tekan **START** pada monitor **HIGH** atau **MEDIUM** sesuai paket yang mau diproses. Monitor tetap diaktifkan setelah browser dibuka lagi sampai admin menekan **STOP**. Saat semua browser admin ditutup, bot tetap menyimpan request di Railway dan menunggu monitor tersedia.
4. Untuk uji pertama, kirim satu nickname tes di tiap channel yang dipakai. Cek log extension, paket yang diproses, dan emoji di pesan Discord. Setelah itu, nyalakan monitor di dua browser admin sekaligus dan periksa mereka memproses request berbeda. Jika sudah menggunakan extension Railway versi sebelumnya, klik **Reload** pada kartunya di `chrome://extensions` setelah mengganti file dengan versi ini.

Di Railway **Deployments → View Logs**, baris `Antrean MEDIUM baru` atau `Antrean HIGH baru` mengonfirmasi nickname sudah masuk. `digabung` berarti pesan dikaitkan ke pekerjaan dengan nickname yang sama yang masih aktif. Bot mulai membaca pesan baru setelah terhubung ke Discord.

Saat startup, bot juga membaca **24 jam terakhir** di setiap channel yang disetel. Pemindaian riwayat melewati pesan yang sudah punya emoji reaksi apa pun dari siapa pun. Pesan tanpa reaksi dengan format klaim yang valid masuk ke paket sesuai channel. Jika pesan sudah punya hasil di database dan reaksinya hilang, bot menjadwalkan ulang reaksinya. Setiap 5 menit, bot memeriksa pesan setelah pemindaian terakhir. Pesan baru tetap masuk saat diterima.

Cek ringkasan `Riwayat MEDIUM` atau `Riwayat HIGH` di Railway Logs. `dibaca` adalah jumlah pesan yang diperiksa, `masuk` adalah jumlah pesan baru yang dikaitkan ke pekerjaan, dan `antre` adalah jumlah pekerjaan yang menunggu GCP Auto. `tercatat` menunjukkan pesan sudah ada di database. `bereaksi`, `kuota`, `konten_kosong`, `format_lain`, dan `bot_webhook` menunjukkan alasan lainnya.

Saat GCP Auto bekerja, Railway Logs mencatat `GCP Auto mulai`, `Hasil GCP Auto`, dan `Reaksi` saat emoji sudah dipasang di Discord. Setelah memilih **Deploy Latest Commit**, cek versi bot dari `bot_version` pada `/health` dan commit pada log startup.

## Kuota klaim dan reset admin

Satu pekerjaan aktif langsung memakai satu slot agar satu akun tidak bisa menumpuk request. Insert yang sukses memakai slot sampai direset. Kegagalan dan hasil paket sudah pernah diterima membebaskan slot. User yang sudah mencapai batas mendapat ❌ pada pesan aslinya.

Jalankan `!resetclaims` untuk mengosongkan kuota klaim sukses semua user, atau `!resetclaims 123456789012345678` / `!resetclaims @user` untuk satu user. Gunakan command di channel HIGH atau MEDIUM dari akun yang ada di `ADMIN_IDS`. Bot memberi ✅ pada pesan command yang valid. Request yang sedang berjalan tetap memakai slot, dan reset tidak memproses ulang pesan lama.

## Hasil GameCP yang perlu dicek GM

Extension menyimpan laporan hasil sebelum mengirimnya, sehingga laporan bisa dikirim ulang setelah koneksi pulih. Jika tab/browser berhenti setelah insert mungkin sudah dikirim dan hasil GameCP belum jelas, antrean menahan permintaan untuk **review** tanpa emoji. Ini juga berlaku bila proses tidak melapor dalam 10 menit setelah mulai.

Buka shell pada service Railway yang memegang volume, jalankan `python queue_store.py review`, lalu cek hasil nickname tersebut di GameCP. Setelah hasil dipastikan, jalankan `python queue_store.py resolve ID success` atau `python queue_store.py resolve ID failed` agar bot memasang emoji.

## Uji lokal tanpa akun live

Pasang dependency lewat `python -m pip install -r requirements.txt`, lalu jalankan `python -m unittest discover -s tests -v`. Uji extension memerlukan Node.js 20 atau lebih baru dan menggunakan GameCP serta pesan Discord simulasi.
