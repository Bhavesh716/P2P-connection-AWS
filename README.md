# Resilient Digital Operations: working MVP (AWS IoT, 3D-printer fleet)

Ye project tere deck ke **System Architecture** slide ka working MVP hai. Ek command se poora cloud side deploy hota hai, aur gateway (Greengrass) ek script se install hota hai. Printers simulated hain.

## Architecture ka kaunsa box kahan hai

| Diagram ka box | Is project mein |
|---|---|
| Plant machines (3D printers, PLC/CNC, OPC UA, MTConnect) | `edge/gateway.py` mein 3 simulated printers: MTConnect-style XML, OPC-UA-style JSON, PLC/CNC CSV |
| Edge gateway: read, normalise, filter, local alerts, local buffer, store and forward | `edge/gateway.py` (SQLite disk queue, dead-band filter, range checks, fault/over-temp alerts), Greengrass component |
| Outbound only MQTT over TLS | Gateway sirf IoT Core ko dial karta hai (port 8883), koi port listen nahi karta |
| IoT Core + IoT Rules | `template.yaml`: 3 rules (`data`, `errors`, `alerts`) |
| Lambda: validate, normalise, KPIs, DynamoDB | `backend/process_telemetry` + tables `PrinterStatus`, `KpiState` |
| Lambda: archive raw, S3 (lifecycle IA/Glacier) | `backend/archive_raw` + archive bucket |
| SQS bad-data queue, Lambda handle bad data | `BadDataQueue` (+DLQ), `backend/handle_bad_data`, table `BadData` |
| API Gateway, Lambda, Cognito | HTTP API + JWT authorizer, `backend/api`, Cognito user pool |
| Dashboard | `dashboard/index.html` (S3 static site, Cognito login) |
| SNS fault alerts | Rule `alerts` se SNS email |
| IAM least privilege | Har Lambda ka alag role, sirf zaroori permissions |
| CloudWatch + CloudTrail | 2 alarms, EMF metric `BadMessages`, CloudTrail trail |
| IoT Jobs / remote updates | `edge/publish.sh`: staged rollout + automatic rollback |

## Honest limits (MVP hai, production nahi)

- **Real AWS pe maine deploy nahi kiya.** Maine cfn-lint, 18 unit tests (moto) aur gateway dry-run chalaye. Pehle deploy pe koi chhoti error aa sakti hai, to error yahan paste kar dena.
- Protocols **imitate** kiye gaye hain (format wahi style ka), real OPC UA / MTConnect server nahi hain.
- Gateway apna MQTT connection (`gateway-site1-app`) khud kholta hai, Greengrass nucleus ka IPC use nahi karta. Greengrass sirf deploy, update aur rollback ke liye hai.
- Offline buffer ki size limit nahi hai. Bahut lambe outage mein disk bhar sakti hai.
- Ek hi site, ek hi gateway. KPIs "platform shuru hone ke baad se" ke hain.
- Dashboard ka `index.html` public S3 website pe hai (usme koi data nahi). Saara data Cognito login ke peeche hai.

## Deploy karna (EC2 pe, Step 0 ke baad)

**1. Zip EC2 pe bhej.** Apne laptop se (PowerShell/Terminal), `<IP>` ki jagah EC2 ka Public IPv4 address:
```
scp -i gw-key.pem fleet-mvp.zip ubuntu@<IP>:~
```
(Windows pe key file ke permission ki shikayat aaye to file ko sirf apne user ko readable bana.)

**2. EC2 ke terminal mein:**
```bash
sudo apt install -y unzip python3-venv
unzip fleet-mvp.zip && cd fleet-mvp
export AWS_ACCESS_KEY_ID=xxxx AWS_SECRET_ACCESS_KEY=xxxx AWS_DEFAULT_REGION=ap-south-1
./deploy.sh you@example.com
```
3-5 minute lagte hain. Ant mein dashboard ka URL aur login milta hai. **Email kholke SNS "Confirm subscription" pe click kar**, warna fault emails nahi aayenge.

Agar stack `SiteBucketPolicy` pe fail ho (account public buckets block karta hai), to `PUBLIC_SITE=false ./deploy.sh you@example.com` chala. Phir dashboard laptop pe local chalega, script batayegi.

**3. Gateway install (usi terminal mein):**
```bash
./edge/install-gateway.sh
```
Ye Greengrass install karta hai, `gateway-site1` thing banata hai, aur gateway v1.0.0 deploy karta hai. 2-3 minute baad:
```bash
sudo tail -f /greengrass/v2/logs/com.fleet.Gateway.log
```
`[uplink] connected to IoT Core` dikhna chahiye.

**4. Dashboard khol, login kar.** Printers aur KPIs 10-20 second mein dikhne lagte hain.

## Kaise pata chale ki sab chal raha hai

- IoT Core, MQTT test client, subscribe `printers/#`: data, errors aur alerts aate dikhenge.
- Dashboard: 3 printer cards, KPI table, temperature chart, bad-data panel, archive links.
- Kuch der mein fault aayega (ya over-temp), SNS email aayega.
- S3 archive bucket mein `raw/date=.../printer=.../` files.

## 3 tests (deck ke Test Scenarios)

**Test 1: network down.** Gateway machine pe:
```bash
sudo iptables -A OUTPUT -p tcp --dport 8883 -j DROP    # internet kaat (5 ya 30 minute rakh)
sudo iptables -D OUTPUT -p tcp --dport 8883 -j DROP    # wapas jodo
python3 tools/check_gaps.py --last 600
```
Expected: har printer ke liye `OK, no gaps` aur `time-order==seq-order: True`. Dashboard pe outage ke dauraan data ruka rahega, reconnect ke baad history bhar jayegi. Gateway ko connection tootne ka pata chalne mein 10-20 second lagte hain, us beech ke messages disk queue mein jama hote hain. Duplicate delivery ho to cloud unhe ignore karta hai (idempotent).

**Test 2: alag formats + bad data.** Teeno printers (MTConnect, OPC-UA, PLC) ka data ek hi schema mein DynamoDB mein hai. Gateway jaan-boojhkar 2% readings corrupt karta hai, wo dashboard ke "Bad data caught" panel mein dikhte hain, table mein nahi. Cloud-side validation bhi dekh:
```bash
aws iot-data publish --topic printers/site1/data --cli-binary-format raw-in-base64-out \
  --payload '{"site":"site1","printer":"MTC-01","ts":1764600000000,"seq":1,"state":"EXPLODING","temp":10}'
```
Ye bhi bad-data panel mein "invalid state" ke saath aayega. (10 se zyada bad messages 5 minute mein ho to CloudWatch alarm ka email bhi aa sakta hai. Wo alarm ka demo hai.)

**Test 3: break-in.**
- Inbound: gateway koi port listen nahi karta, aur Security Group mein sirf SSH (tere IP se) khula hai. Kisi **doosre IP** se (AWS CloudShell, ya phone hotspot) check kar:
  ```bash
  for p in 80 443 1883 8883; do timeout 3 bash -c "</dev/tcp/<EC2-IP>/$p" 2>/dev/null && echo "open $p" || echo "closed/filtered $p"; done
  ```
  Sab `closed/filtered` aane chahiye.
- Certificate: pehle deactivate karke dekh (ye reversible hai):
  ```bash
  CERT=$(aws iot list-thing-principals --thing-name gateway-site1 --query 'principals[0]' --output text | awk -F/ '{print $NF}')
  aws iot update-certificate --certificate-id $CERT --new-status INACTIVE
  sudo systemctl restart greengrass
  sudo tail -n 30 /greengrass/v2/logs/greengrass.log      # connection reject hota dikhega
  aws iot update-certificate --certificate-id $CERT --new-status ACTIVE    # wapas
  ```
  Deck mein "revoked" likha hai. `REVOKED` status permanent hota hai, uske baad gateway dobara provision karna padega, isliye ise **sabse aakhir** mein hi karna aur sab screenshots pehle le lena.

## Remote update (IoT Jobs) + rollback

```bash
./edge/publish.sh 1.0.1             # normal update, staged rollout
./edge/publish.sh 1.0.2 --broken    # jaan-boojhkar kharab build
aws greengrassv2 list-installed-components --core-device-thing-name gateway-site1
```
Broken build start hote hi crash hota hai, deployment `FAILED` hota hai aur gateway **apne aap 1.0.1 pe wapas** aa jata hai. Console mein IoT Core, Greengrass, Deployments, aur IoT Core, Remote actions, Jobs dono jagah status dikhega.

## KPI definitions (dashboard wale numbers)

| KPI | Formula |
|---|---|
| Utilisation | running time / scheduled (observed) time |
| Availability | running time / (scheduled time - planned stops) |
| Performance | time-weighted average speed of running samples / 100 |
| Quality | good parts / total parts |
| OEE | availability x performance x quality |
| Downtime | planned (STOPPED) + unplanned (FAULT), MTTR = fault time / faults |
| Faults / 100 print-hours | faults / running hours x 100, MTBF = running time / faults |

## Agar kuch na chale

- **Dashboard khali:** gateway log dekh (`sudo tail -f /greengrass/v2/logs/com.fleet.Gateway.log`). IoT Core MQTT test client mein `printers/#` pe data aa raha hai?
- **Data MQTT mein hai, DynamoDB mein nahi:** CloudWatch Logs mein `process-telemetry` Lambda ke logs dekh, aur IoT Rule ka error.
- **Deployment fail:** Greengrass log `sudo tail -n 100 /greengrass/v2/logs/greengrass.log`.
- **`publish.sh` S3 access error:** Greengrass ka Token Exchange Role artifact bucket padh sake, uski policy script khud lagati hai, par IAM user ke paas `iam:PutRolePolicy` hona chahiye (AdministratorAccess mein hota hai).

## Kharcha

Lagbhag poora free-tier / pay-per-use hai (DynamoDB on-demand, Lambda, S3). Asli kharcha EC2 hai (~Rs.2/ghanta), CloudTrail extra copy aur Greengrass nahi. Lab ke baad:
```bash
./cleanup.sh        # stack, buckets, Greengrass thing sab hata deta hai
```
Phir EC2 terminate kar aur IAM lab user ki access key delete kar.

## Tests (optional)

```bash
pip install moto[dynamodb,s3,sqs] pytest
python3 -m pytest tests -q      # 18 tests: KPI maths, duplicates, replay order, bad data, outage buffer
```
