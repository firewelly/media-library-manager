import os
import re
from typing import List, Dict, Any
from .video_analyzer_local_model_adult import VideoAnalyzerLocalModelAdult
from .video_analyzer_pipeline import PipelineVideoAnalyzer

# 结构化分析中可作为"简介"的段落（与提示词输出保持一致）
DESCRIPTION_SECTIONS = ("女性主角", "服装穿着", "场景环境", "情节剧情", "行为姿势")


def extract_description_from_analysis(analysis_text: str, max_length: int = 1000) -> str:
    """从结构化分析文本中提取简介（仅用于新记录，已有简介不会被覆盖）。

    旧版分析器会把描述写入 videos.description，新版只存标签。
    这里按提示词的分段格式拼接前几个【】段，风格与旧数据一致。
    """
    if not analysis_text:
        return ""

    parts = []
    for section in DESCRIPTION_SECTIONS:
        match = re.search(rf'【{section}】\s*([^\n【]+)', analysis_text)
        if not match:
            continue
        value = match.group(1).strip().strip('：:').strip()
        if not value or value in ("无", "无。", "无，"):
            continue
        parts.append(f"【{section}】{value}")

    description = " ".join(parts)
    if not description:
        # 模型按格式输出但五段全是"无"：不写简介，避免存一堆无意义文本
        if any(f"【{section}】" in analysis_text for section in DESCRIPTION_SECTIONS):
            return ""
        # 完全没有结构化段落时退化为分析文本（与旧版行为一致）
        description = re.sub(r'\s+', ' ', analysis_text).strip()

    if len(description) > max_length:
        description = description[:max_length - 3] + "..."

    return description.strip()

class VideoContentAnalyzer:
    def __init__(self, db_path="media_library.db", use_pipeline=False, max_workers=3):
        self.db_path = db_path
        self.use_pipeline = use_pipeline
        self.max_workers = max_workers
        
        self.analyzer = VideoAnalyzerLocalModelAdult(
            api_base_url="https://api.siliconflow.cn",
            model_name="Qwen/Qwen3-VL-30B-A3B-Instruct",
            verbose=True
        )
        
        if use_pipeline:
            self.pipeline_analyzer = PipelineVideoAnalyzer(
                api_base_url="https://api.siliconflow.cn",
                model_name="Qwen/Qwen3-VL-30B-A3B-Instruct",
                max_api_workers=max_workers,
                verbose=True
            )

    def analyze_video_content(self, video_path, min_frames=100, max_interval=10, max_frames=300):
        """
        Analyze video content and return tags.
        Arguments min_frames, max_interval, max_frames are kept for compatibility 
        but are largely ignored in favor of the new model's optimal settings (5-8 frames).
        """
        try:
            result = self.analyzer.analyze_video(video_path)
            
            if not result.get('success', False):
                return {'error': result.get('error', 'Unknown error')}
            
            analysis_text = result.get('analysis', '')
            generated_tags = self.analyzer.extract_tags_from_analysis(analysis_text)
            
            return {
                'generated_tags': generated_tags,
                'description': extract_description_from_analysis(analysis_text),
                'frames_analyzed': result.get('frames_extracted', 0),
                'analysis_text': analysis_text,
                'summary': {'generated_tags': generated_tags}
            }
        except Exception as e:
            return {'error': str(e)}

    # 首次均匀采样失败后的随机重采样次数（共 1 + RETRY_PASSES 次机会，全部失败才标<无标签>）
    RANDOM_RETRY_PASSES = 2

    def analyze_video_content_with_retry(self, video_path):
        """
        带重试的视频内容分析：
        1. 先用默认方式（均匀采样，短片8帧/长片最多30帧）分析
        2. 如果没有生成标签，用30帧随机采样重试 RANDOM_RETRY_PASSES 次
        3. 如果仍然没有标签，返回特殊标记 'no_tag'

        Returns:
            dict: 包含 generated_tags, frames_analyzed, retry_used, analysis_text
        """
        try:
            result = self.analyzer.analyze_video(video_path)

            if not result.get('success', False):
                error = result.get('error', 'Unknown error')
                return {'error': error, 'generated_tags': [], 'retry_used': False}

            analysis_text = result.get('analysis', '')
            generated_tags = self.analyzer.extract_tags_from_analysis(analysis_text)

            if generated_tags:
                return {
                    'generated_tags': generated_tags,
                    'description': extract_description_from_analysis(analysis_text),
                    'frames_analyzed': result.get('frames_extracted', 0),
                    'analysis_text': analysis_text,
                    'retry_used': False,
                    'summary': {'generated_tags': generated_tags}
                }

            print(f"   首次分析未生成标签，开始30帧随机采样重试（最多{self.RANDOM_RETRY_PASSES}次）...")

            prompt = self.analyzer._generate_analysis_prompt_adult(video_path)
            last_analysis = analysis_text
            frames_analyzed = result.get('frames_extracted', 0)
            retry_used = False

            for attempt in range(1, self.RANDOM_RETRY_PASSES + 1):
                frames_base64 = self.analyzer.extract_frames_random(video_path, num_frames=30)

                if not frames_base64:
                    print(f"   第{attempt}次随机采样未能提取帧，跳过")
                    continue

                retry_used = True
                retry_result = self.analyzer.analyze_frames_with_local_model(frames_base64, prompt)
                frames_analyzed = len(frames_base64)

                if retry_result.get('success', False):
                    last_analysis = retry_result.get('analysis', '')
                    retry_tags = self.analyzer.extract_tags_from_analysis(last_analysis)

                    if retry_tags:
                        print(f"   第{attempt}次随机重采样成功，获得标签: {', '.join(retry_tags)}")
                        return {
                            'generated_tags': retry_tags,
                            'description': extract_description_from_analysis(last_analysis),
                            'frames_analyzed': frames_analyzed,
                            'analysis_text': last_analysis,
                            'retry_used': True,
                            'summary': {'generated_tags': retry_tags}
                        }
                else:
                    last_analysis = ''

            print(f"   {self.RANDOM_RETRY_PASSES}次随机重采样仍未生成标签，标记为<无标签>")
            return {
                'generated_tags': [],
                'description': extract_description_from_analysis(last_analysis),
                'frames_analyzed': frames_analyzed,
                'retry_used': retry_used,
                'analysis_text': last_analysis,
                'no_tag': True
            }

        except Exception as e:
            return {'error': str(e), 'generated_tags': [], 'retry_used': False}
    
    def analyze_videos_batch(self, video_paths: List[str], progress_callback=None) -> List[Dict[str, Any]]:
        """
        Batch analyze multiple videos using pipeline mode.
        
        Args:
            video_paths: List of video file paths
            progress_callback: Optional callback function for progress updates
            
        Returns:
            List of analysis results for each video
        """
        if not self.use_pipeline or not hasattr(self, 'pipeline_analyzer'):
            results = []
            for i, path in enumerate(video_paths):
                result = self.analyze_video_content(path)
                results.append({'path': path, 'result': result})
                if progress_callback:
                    progress_callback(i, len(video_paths), path, result)
            return results
        
        videos = [{'id': i, 'path': p, 'title': os.path.basename(p)} 
                  for i, p in enumerate(video_paths)]
        
        def pipeline_progress(stage, task):
            if progress_callback:
                idx = task.video_id
                if stage == 'api_completed':
                    result = {
                        'generated_tags': task.final_tags,
                        'frames_analyzed': len(task.frames_base64),
                        'analysis_text': task.api_result.get('analysis', ''),
                        'error': task.api_error if task.api_error else None
                    }
                    progress_callback(idx, len(video_paths), task.video_path, result)
        
        self.pipeline_analyzer.progress_callback = pipeline_progress
        completed_tasks = self.pipeline_analyzer.analyze_videos(videos)
        
        results = []
        for task in completed_tasks:
            result = {
                'generated_tags': task.final_tags,
                'frames_analyzed': len(task.frames_base64),
                'analysis_text': task.api_result.get('analysis', ''),
                'error': task.api_error if task.api_error else None
            }
            results.append({'path': task.video_path, 'result': result})
        
        return results
