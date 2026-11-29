import type { CapacitorConfig } from '@capacitor/cli';

const config: CapacitorConfig = {
  appId: 'com.americanexplorationmaps.prospectors',
  appName: 'Prospectors Exploration Map',
  webDir: process.env.CAPACITOR_PLATFORM === 'ios' ? 'ios-dist' : 'android-dist'
};

export default config;
