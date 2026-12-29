// Adding a panel = create js/panels/<name>.js + add it to the right zone below.
import camera from "./panels/camera.js";
import move from "./panels/move.js";
import comm from "./panels/comm.js";
import sensors from "./panels/sensors.js";
import brain from "./panels/brain.js";
import graph from "./panels/graph.js";
import poses from "./panels/poses.js";
import servos from "./panels/servos.js";
import log from "./panels/log.js";
import crashlog from "./panels/crashlog.js";
import power from "./panels/power.js";
import update from "./panels/update.js";

export const registry = {
  cockpitMove: [move, brain, update],
  cockpitCamera: [camera, poses],
  cockpitSide: [comm, sensors],
  bridgeLog: [log, crashlog],
  graph: [graph],
  tools: [servos, power],
};
