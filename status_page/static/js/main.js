// Entry point: each module registers its own handlers on the bus; this wires
// them up in order and starts the data sources (overview poll, event stream).
import { initTheme } from "./theme.js";
import { initTabs } from "./tabs.js";
import { initPersonality } from "./personality.js";
import { initOverview } from "./overview.js";
import { initSkills } from "./skills.js";
import { initPermissions } from "./permissions.js";
import { initIdle } from "./idle.js";
import { initPlans } from "./plans.js";
import { initSkillImport } from "./skill-import.js";
import { initSkillSettings } from "./skill-settings.js";
import { initTasks } from "./tasks.js";
import { initThinking } from "./thinking.js";
import { initTimeline } from "./timeline.js";
import { initLooks } from "./looks.js";
import { initAnimations } from "./animations.js";
import { initBuild } from "./build.js";
import { initSettings } from "./settings.js";
import { initLanguage } from "./language.js";
import { initPersonalities } from "./personalities.js";
import { initConfig } from "./config.js";
import { initResources } from "./resources.js";
import { initSidecars } from "./sidecars.js";
import { initLogs } from "./logs.js";
import { initLlmSetup } from "./llm-setup.js";
import { connectStream } from "./stream.js";

initTheme();
initLlmSetup();
initPersonality();
initSkills();
initPermissions();
initIdle();
initTasks();
initPlans();
initSkillImport();
initSkillSettings();
initThinking();
initTimeline();
initLogs();
initResources();
initSidecars();
initLooks();
initAnimations();
initBuild();
initSettings();
initLanguage();
initPersonalities();
initConfig();
initTabs(); // after the listeners above, so the first "tab" event reaches them
initOverview(); // starts polling; the first result fans out to every panel
connectStream();
