/// <reference lib="dom" />

declare global {
  /** vendor 脚本注入的全局(vad-web,经 /vendor 挂载加载) */
  interface MicVADOptions {
    model: string;
    baseAssetPath: string;
    onnxWASMBasePath: string;
    onSpeechStart: () => void;
    onSpeechRealStart: () => void;
    onVADMisfire: () => void;
    onSpeechEnd: (audio: Float32Array) => void;
    onError: (e: unknown) => void;
    redemptionMs: number;
    preSpeechPadMs: number;
    minSpeechMs: number;
    /** 自定义采集流(默认用内置 getUserMedia 参数) */
    getStream?: () => Promise<MediaStream>;
    /** 暂停后重新开始聆听时重新获取流 */
    resumeStream?: () => Promise<MediaStream>;
    /** 暂停聆听时释放麦克风 */
    pauseStream?: (stream: MediaStream) => Promise<void>;
  }

  interface MicVADInstance {
    start(): Promise<void> | void;
    pause(): void;
    destroy?: () => Promise<void> | void;
  }

  interface Window {
    vad: {
      // vad-web 的 MicVAD 类,静态工厂方法 new()(引号避免与构造签名冲突)
      MicVAD: {
        "new"(options: MicVADOptions): Promise<MicVADInstance>;
      };
    };
  }
}

export {};
