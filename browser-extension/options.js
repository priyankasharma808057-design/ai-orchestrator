import { loadConfig, saveConfig, sutra } from "./common.js";

const $ = (id) => document.getElementById(id);
$("extId").textContent = chrome.runtime.id;

loadConfig().then(({ port, key }) => {
  $("port").value = port;
  $("key").value = key;
});

$("save").addEventListener("click", async () => {
  $("result").className = "status";
  $("result").textContent = "Testing…";
  await saveConfig($("port").value, $("key").value);
  try {
    await sutra("/ping");
    $("result").className = "status ok";
    $("result").textContent = "Connected to Sutra.";
  } catch (e) {
    $("result").className = "status err";
    $("result").textContent = e.message;
  }
});
