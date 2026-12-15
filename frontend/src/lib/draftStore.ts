import { generateUuidHex } from './format';

export type TargetPresetId = '26.1' | '26.1.1' | '26.1.2' | '26.3' | '26.4' | 'custom';

export interface LaunchpadDraft {
  operationId: string;
  projectName: string;
  sourceMode: 'remote' | 'local';
  sourceRepository: string;
  sourceRevision: string;
  localSourceToken: string | null;
  localDisplayPath: string;
  localWorkspaceMode: 'git_worktree' | 'copy' | 'direct';
  localBranchName: string;
  directWorkspaceConfirmed: boolean;
  sourceMinecraft: string;
  sourceLoader: 'forge' | 'neoforge' | 'fabric';
  sourceLoaderVersion: string;
  targetPreset: TargetPresetId;
  targetMinecraft: string;
  targetLoader: 'forge' | 'neoforge' | 'fabric';
  targetLoaderVersion: string;
  startStage: 'preparation' | 'planning' | 'coding' | 'verification' | 'artifact_verification';
  validationScope: 'full' | 'compile_package';
}

export function createInitialLaunchpadDraft(
  defaultWorkspaceMode: 'git_worktree' | 'copy' | 'direct' = 'git_worktree',
): LaunchpadDraft {
  return {
    operationId: generateUuidHex(),
    projectName: '',
    sourceMode: 'local',
    sourceRepository: '',
    sourceRevision: '',
    localSourceToken: null,
    localDisplayPath: '',
    localWorkspaceMode: defaultWorkspaceMode,
    localBranchName: '',
    directWorkspaceConfirmed: false,
    sourceMinecraft: '1.20.1',
    sourceLoader: 'forge',
    sourceLoaderVersion: '',
    targetPreset: '26.1',
    targetMinecraft: '26.1',
    targetLoader: 'neoforge',
    targetLoaderVersion: '',
    startStage: 'preparation',
    validationScope: 'full',
  };
}
