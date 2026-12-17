"""
*TL;DR
Start docker containers;
"""
from typing import List, Callable, Dict
import socket
import docker
import threading
from enum import Enum
from logzero import logger
import uuid
import requests

from common import LauncherException
from .launcher import QoSParams

class DockerContainerStatus(str, Enum):
    """Docker container statuses enum; TODO: add more."""
    created = 'created'
    restarting = 'restarting'
    running = 'running'
    removing = 'removing'
    paused = 'paused'
    exited = 'exited'
    dead = 'dead'

class DockerClient(QoSParams):
    """
        Docker client wrapper. Implements QoSParams interface to return
        docker-specific qos config
    """
    # where to find run options in settings and default vaules 
    # (TODO: rely on Dynaconf validator and defaults, if possible)
    _IMAGE_OPTS = { 'key': 'image', 'dft_opts': 'python' }

    # where to find run options in settings and default vaules
    # (TODO: rely on Dynaconf validator and defaults, if possible)
    _RUN_OPTS = { 'key': 'run_opts', 'dft_opts': {
                    'auto_remove': True,
                    'stdin_open': True,
                    'detach': True,
                    #'cap_drop': 'all',
                    'working_dir': '/usr/src/app',
                    #'cpu_count': 1,
                    #'cpu_period': 100000,
                    #'cpu_quota': 25000 
                    }
                }
    # attach_socket options: include stdin, stdout, stderr
    _CTN_SOCK_OPTS = {'stdin': 1, 'stdout': 1, 'stderr': 1, 'stream': 1}
    
    def __init__(self, **kwargs) -> None:
        self._settings = kwargs
        self._container = None
        
        # image to run
        self.image = self._settings.get(
                            DockerClient._IMAGE_OPTS['key'],
                            DockerClient._IMAGE_OPTS['dft_opts'])
        
        # options we use to run our containers; user settings override defaults
        self._run_opts = { **DockerClient._RUN_OPTS['dft_opts'], **self._settings.get( DockerClient._RUN_OPTS['key'], {} )}
        
        try:
            self._client = docker.from_env()
        except docker.errors.DockerException as docker_exception:
            raise LauncherException(f"[DockerClient] Error starting docker (is the docker daemon running ?). {docker_exception}") from docker_exception
        
    def wait_for_container(self, container, exit_notify_call):
        """Called within dedicated thread to wait for a container to exit"""

        try:
            container.wait()
        except docker.errors.NotFound:
            logger.warning("Container exited before we could wait on it.")

        exit_notify_call()
        
    def __del__(self) -> None:
        """ Cleanup """
        # cleanup container
        if self._container:     
            try:
                self._container.stop() # should delete the container; auto_remove = True
            except docker.errors.NotFound as docker_err:
                # container might be stopped already; skipping for now
                pass 

    def start_attached(self, command: str, id: str=None, workdir_mount_source: str=None, exit_notify: Callable=None, **kwargs) -> socket.SocketIO:
        """
            Start command on container image with options received and stdin/stdout attached to
            a socket
            This call returns immediately the socket attached to the container's stdin/stdout
            Arguments are passed to docker run:
            https://docker-py.readthedocs.io/en/stable/containers.html#docker.models.containers.ContainerCollection.run

            Arguments
            ---------
                command:
                    command to execute on the container
                id: 
                    caller-supplied identifier to later get the container
                workdir_mount_source:
                    host path where the container workdir will be mounted
                exit_notify:
                    a callable to deliver container exit notification to
                kwargs:
                    User options passed to docker run as follows:
                    https://docker-py.readthedocs.io/en/stable/containers.html#docker.models.containers.ContainerCollection.run

            Returns
                A socket attached to the container's stdin/stdout
        """        
        if id is None:
            id = str(uuid.uuid4())

        if workdir_mount_source:
            if 'volumes' in kwargs:
                # append workdir mount to caller-provided volumes
                kwargs['volumes'].append( f"{workdir_mount_source}:{self._settings['workdir']}" )
            else:
                kwargs['volumes'] = [ f"{workdir_mount_source}:{self._settings['workdir']}" ]
                            
        # merge user options with ours such; ours will override user options
        run_options = {'image':self.image, 'command': command, **self._run_opts, **kwargs}

        # run container
        self._container = self._client.containers.run(**run_options) 

        # attach socket
        sock = self._container.attach_socket(params=DockerClient._CTN_SOCK_OPTS)

        # setup thread to wait for container to exit
        if exit_notify:
            monitor_thread = threading.Thread(target=self.wait_for_container, args=(self._container,exit_notify))
            monitor_thread.start()
          
        return sock

    def __get_cpu_percent(self, d: Dict) -> float:
        """Return cpu percentage from docker stats, calculated like the 'docker stats' command does.
           A reply has two samples, so no state is kept between calls (several threads get stats).
        """
        cpu, previous = d["cpu_stats"], d.get("precpu_stats") or {}
        cpu_delta = cpu["cpu_usage"]["total_usage"] - (previous.get("cpu_usage") or {}).get("total_usage", 0)
        system_delta = cpu["system_cpu_usage"] - previous.get("system_cpu_usage", 0)
        if cpu_delta <= 0 or system_delta <= 0:
            return 0.0
        online_cpus = cpu.get("online_cpus") or len(cpu["cpu_usage"].get("percpu_usage") or [None])
        return round(cpu_delta / system_delta * online_cpus * 100.0, 2)

    def __get_mem_usage(self, d: Dict) -> int:
        """Return memory usage in bytes from docker stats, without the file cache that can be freed
           (like the 'docker stats' command).
        """
        mem = d["memory_stats"]
        details = mem.get("stats") or {}
        # the first name is from cgroup v1, the second from v2; v1 has both
        cache = details.get("total_inactive_file", details.get("inactive_file", 0))
        return mem["usage"] - cache if cache < mem["usage"] else mem["usage"]

    def __get_blkio_stats(self, d: Dict) -> int:
        """Return total block I/O bytes (read + write) from docker stats."""
        entries = (d.get("blkio_stats") or {}).get("io_service_bytes_recursive") or []
        return sum(e.get("value", 0) for e in entries)

    def __get_network_stats(self, d: Dict) -> Dict:
        """ Get network bytes from docker stats
            adapted from: https://github.com/TomasTomecek/sen/blob/62a6d26fcbf40e32f8c39a9754143f3ec1c83bb9/sen/util.py#L210
        """
        networks = d.get("networks", None)
        if not networks:
            return { 'rx_bytes': 0, 'tx_bytes': 0, 'rx_packets': 0, 'tx_packets': 0 }
        rb = 0
        tb = 0
        rp = 0
        tp = 0
        for if_name, data in networks.items():
            rb += data["rx_bytes"]
            tb += data["tx_bytes"]
            rp += data["rx_packets"]
            tp += data["tx_packets"]
        return { 'rx_bytes': rb, 'tx_bytes': tb, 'rx_packets': rp, 'tx_packets': tp }

    def get_stats(self) -> Dict:
        if not self._container:
            raise LauncherException(f"[DockerClient] Container not running!")
        
        try: 
            ctn_stats = self._container.stats(decode=False, stream=False)
        except docker.errors.NotFound:
            raise LauncherException(f"[DockerClient] Container not running!")
        except requests.exceptions.JSONDecodeError:
            raise LauncherException(f"[DockerClient] Decode error!")

        try:
            cpu_percent = self.__get_cpu_percent(ctn_stats)
            mem_usage = self.__get_mem_usage(ctn_stats)
        except KeyError as key_err:
            # docker leaves these out once the container has exited
            raise LauncherException("[DockerClient] No cpu or memory stats (container not running?)!") from key_err

        return { **ctn_stats,
                'cpu_percent': cpu_percent,
                'mem_usage': mem_usage,
                'blkio_bytes': self.__get_blkio_stats(ctn_stats),
                **self.__get_network_stats(ctn_stats) }
    
    def stop(self):
        if not self._container:
            raise LauncherException(f"[DockerClient] Container not running!")

        try:
            self._container.stop()
        except docker.errors.NotFound as docker_err:
            raise LauncherException(f"[DockerClient] Container not running!") from docker_err

    def kill(self):
        if not self._container:
            raise LauncherException(f"[DockerClient] Container not running!")

        try:
            self._container.kill()
        except docker.errors.NotFound as docker_err:
            raise LauncherException(f"[DockerClient] Container not running!") from docker_err

    def is_running(self):
        """ return True if container is running; False otherwise
        """
        if not self._container:
            return False
        
        status = self._container.status
        
        if status == DockerContainerStatus.running: 
            return True
        
        return False
        
    def get_qos_config(self, **kwargs):
        """Given a request, return docker-specific qos parameters"""
        # TODO: QoS according to module properties; Add real-time config:
        # https://docs.docker.com/config/containers/resource_constraints/#configure-the-realtime-scheduler
        return {}
