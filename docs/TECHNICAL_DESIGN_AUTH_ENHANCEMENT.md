# Technical Design: Enhanced Authentication Methods for Cluster Access (Issue #66)

> **Status: historical design notes, partially implemented. Checked against
> the code 2026-11-28.** Treat everything below as the original proposal, not
> as a description of current behaviour.
>
> - **Built:** `ClusterConfig.use_env_password` and `.password_env_var`
>   (`clustrix/config.py`); the environment-aware
>   password chain in `clustrix/auth_fallbacks.py` (`get_cluster_password`,
>   `setup_auth_with_fallback`), reached via
>   `clustrix.setup_ssh_keys_with_fallback`.
> - **Different from the proposal:** a stored or environment password is
>   never read directly. `ClusterConfig.get_env_password()` was removed; every
>   secret is released by `clustrix/credential_release.py::release_credential`,
>   which checks the host and where it was named. Host keys are verified by
>   `clustrix/ssh_security.py::configure_host_key_policy`, never by setting
>   paramiko's `AutoAddPolicy` directly. `cache_credentials` and
>   `credential_cache_ttl` are accepted but do nothing
>   (`config.DEAD_BUT_ACCEPTED_FIELDS`): there is no credential cache. The
>   notebook widget is `clustrix/modern_notebook_widget.py`.
> - **Built, then deleted (#122):** `AuthenticationManager`
>   (`clustrix/auth_manager.py`) and the methods in `clustrix/auth_methods.py`.
>   Nothing else in clustrix imported them.
> - **Not built:** `create_cluster_widget`, `clustrix/validation.py`
>   (`validate_cluster_auth`, `validate_ssh_key_auth`,
>   `validate_kerberos_auth`), Kerberos/GSSAPI authentication, the
>   `--use-env-password` / `--password-env-var` / `--no-interactive` CLI flags,
>   and `scripts/validate_auth_continuous.py`.
> - Only `slurm`, `ssh`, `huggingface` and `local` are cluster types; `pbs`,
>   `sge` and `kubernetes` raise `ValueError` (#140-#142). The
>   `@pytest.mark.integration` marker below is not registered.

## Overview

This document outlines the technical design for implementing enhanced authentication methods in Clustrix, addressing issue #66. The design focuses on providing seamless authentication fallbacks using environment variables and SSH keys for enterprise clusters.

## Goals

1. **Seamless Authentication**: Users should be able to connect to clusters without manual intervention when possible
2. **Security**: Credentials should be stored and handled securely using environment variables and SSH keys
3. **Flexibility**: Support multiple authentication methods with intelligent fallback mechanisms
4. **User Experience**: Clear feedback and guidance when authentication requires user action
5. **Continuous Validation**: Validate on real clusters (gpu.example.edu and hpc2.example.edu) from the first implementation step

## Current State

### Existing Components

1. **SSH Key Management** (`clustrix/ssh_utils.py`)
   - Automatic SSH key generation and deployment
   - Key rotation capabilities
   - SSH config file management

2. **Authentication Fallbacks** (`clustrix/auth_fallbacks.py`)
   - Environment-aware password retrieval
   - Support for Colab, notebooks, CLI, and scripts

3. **Environment Variable Support** (`clustrix/auth_fallbacks.py`)
   - Environment-aware password retrieval from secure variables
   - Support for Colab, notebooks, CLI, and scripts

4. **Widget Interface** (`clustrix/notebook_magic.py`)
   - Cluster configuration widget with SSH setup
   - Password field for initial setup

## Proposed Architecture

### Authentication Flow

```
┌─────────────────────┐
│   User Connection   │
│      Request        │
└──────────┬──────────┘
           │
           v
┌─────────────────────┐
│  Auth Requirements  │
│     Detection       │
└──────────┬──────────┘
           │
           v
┌─────────────────────┐     ┌─────────────────────┐
│   SSH Key Auth      │────>│     Success?        │
└─────────────────────┘     └──────┬──────────────┘
                                   │ No
                                   v
┌─────────────────────┐     ┌─────────────────────┐
│  Kerberos/GSSAPI    │────>│     Success?        │
│   (if required)     │     └──────┬──────────────┘
└─────────────────────┘            │ No
                                   v
┌─────────────────────┐     ┌─────────────────────┐
│ Environment Variable │────>│     Success?        │
│  (if configured)    │     └──────┬──────────────┘
└─────────────────────┘            │ No
                                   v
┌─────────────────────┐     ┌─────────────────────┐
│   Widget Password   │────>│     Success?        │
│      Check          │     └──────┬──────────────┘
└─────────────────────┘            │ No
                                   v
┌─────────────────────┐
│  Interactive Prompt │
│  (CLI/GUI based)    │
└─────────────────────┘
```

### Component Design

#### 1. Enhanced Configuration with Environment Variable Support

Update `clustrix/config.py`:

```python
@dataclass
class ClusterConfig:
    """Enhanced cluster configuration with auth options"""
    # Existing fields...
    
    # Authentication options
    use_env_password: bool = False
    password_env_var: str = ""  # Name of environment variable containing password
    
    # Other auth settings
    cache_credentials: bool = True
    credential_cache_ttl: int = 300  # 5 minutes
    
    # Removed: the password now comes from
    # credential_release.release_credential, which checks the host first.
    def get_env_password(self) -> Optional[str]:
        """Get password from specified environment variable"""
        if self.use_env_password and self.password_env_var:
            return os.environ.get(self.password_env_var)
        return None
```

#### 2. Enhanced Widget with Dynamic Fields

Update `clustrix/notebook_magic.py`:

```python
def create_cluster_widget(config: ClusterConfig = None) -> widgets.VBox:
    """Create enhanced cluster configuration widget with dynamic auth options"""
    
    # Basic cluster configuration fields
    cluster_type = widgets.Dropdown(
        options=['slurm', 'ssh', 'huggingface', 'local'],
        value=config.cluster_type if config else 'ssh',
        description='Cluster Type:'
    )
    
    hostname = widgets.Text(
        value=config.cluster_host if config else '',
        placeholder='cluster.university.edu',
        description='Hostname:'
    )
    
    username = widgets.Text(
        value=config.username if config else os.getenv('USER', ''),
        placeholder='username',
        description='Username:'
    )
    
    # Password field for immediate use/SSH setup
    password_input = widgets.Password(
        value='',
        placeholder='Password for SSH setup',
        description='Password:',
    )
    
    # Authentication Options Section
    auth_header = widgets.HTML(
        value='<h4>Authentication Options</h4>'
    )
    
    # Environment Variable Option
    use_env_password = widgets.Checkbox(
        value=config.use_env_password if config else False,
        description='Use Environment Variable',
        style={'description_width': 'initial'}
    )
    
    password_env_var = widgets.Text(
        value=config.password_env_var if config else '',
        placeholder='e.g., CLUSTER_PASSWORD',
        description='Variable name:',
        layout=widgets.Layout(display='none')  # Hidden by default
    )
    
    # SSH Key Setup
    setup_button = widgets.Button(
        description='Setup SSH Keys',
        button_style='primary',
        tooltip='Generate and deploy SSH keys to the cluster'
    )
    
    force_refresh = widgets.Checkbox(
        value=False,
        description='Force key refresh',
        tooltip='Replace existing SSH keys'
    )
    
    # Status displays
    auth_status = widgets.HTML(
        value='<i>Authentication not configured</i>'
    )
    
    status_output = widgets.Output()
    
    # Dynamic field visibility handlers
    def on_env_toggle(change):
        """Show/hide environment variable field"""
        if change['new']:
            password_env_var.layout.display = 'flex'
        else:
            password_env_var.layout.display = 'none'
        update_auth_status()
    
    def update_auth_status():
        """Update authentication status display"""
        methods = []
        if use_env_password.value:
            methods.append("Environment Variable")
        
        if methods:
            auth_status.value = f'<span style="color: green">Auth methods: {", ".join(methods)}</span>'
        else:
            auth_status.value = '<i>Using standard authentication</i>'
    
    # Attach observers
    use_env_password.observe(on_env_toggle, names='value')
    
    def on_setup_ssh_keys(b):
        """Enhanced SSH setup with authentication fallback"""
        with status_output:
            status_output.clear_output()
            
            # Update config with current widget values
            config = ClusterConfig(
                cluster_type=cluster_type.value,
                cluster_host=hostname.value,
                username=username.value,
                use_env_password=use_env_password.value,
                password_env_var=password_env_var.value
            )
            
            # Initialize auth manager
            auth_manager = AuthenticationManager(config)
            
            # Set widget password if provided
            if password_input.value:
                auth_manager.set_widget_password(password_input.value)
            
            print(f"🔐 Setting up SSH keys for {username.value}@{hostname.value}")
            
            # Get password through auth chain
            password = auth_manager.get_password_for_setup()
            
            if not password:
                print("❌ Could not obtain password for SSH setup")
                return
            
            # Validate on real cluster immediately
            print("\n🧪 Validating authentication on cluster...")
            if validate_cluster_auth(config, password):
                print("✅ Authentication validated successfully!")
            else:
                print("⚠️  Authentication validation failed - continuing with setup anyway")
            
            # Continue with SSH setup
            try:
                result = setup_ssh_keys(
                    hostname=hostname.value,
                    username=username.value,
                    password=password,
                    key_type='ed25519',  # Default to secure key type
                    force_refresh=force_refresh.value
                )
                
                # Clear password field for security
                password_input.value = ''
                
                # Update status
                auth_status.value = '<span style="color: green">✅ SSH keys configured successfully</span>'
                
                # Validate SSH key auth works
                print("\n🧪 Validating SSH key authentication...")
                if validate_ssh_key_auth(config):
                    print("✅ SSH key authentication working!")
                else:
                    print("⚠️  SSH key authentication not working yet")
                
            except Exception as e:
                print(f"❌ SSH setup failed: {e}")
                auth_status.value = f'<span style="color: red">❌ Setup failed: {e}</span>'
    
    setup_button.on_click(on_setup_ssh_keys)
    
    # Layout with sections
    basic_section = widgets.VBox([
        widgets.HTML('<h4>Cluster Configuration</h4>'),
        cluster_type,
        hostname,
        username,
        password_input
    ])
    
    auth_section = widgets.VBox([
        auth_header,
        use_env_password,
        password_env_var,
        auth_status
    ])
    
    ssh_section = widgets.VBox([
        widgets.HTML('<h4>SSH Key Setup</h4>'),
        widgets.HBox([setup_button, force_refresh]),
        status_output
    ])
    
    # Return complete widget
    return widgets.VBox([
        basic_section,
        auth_section,
        ssh_section
    ])
```

#### 3. Enhanced Authentication Manager with Environment Variable Support

Create `clustrix/auth_manager.py`:

```python
class AuthenticationManager:
    """Unified authentication management with configurable methods"""
    
    def __init__(self, config: ClusterConfig):
        self.config = config
        self.widget_password = None
        self.password_cache = {}  # Cache with TTL
    
    def get_password_for_setup(self) -> Optional[str]:
        """Get password for SSH key setup using configured methods"""
        # Try methods in order based on configuration
        
        # 1. Check widget password first (immediate use)
        if self.widget_password:
            password = self.widget_password
            self.widget_password = None  # Clear after use
            return password
        
        # 2. Try environment variable if configured
        if self.config.use_env_password:
            password = self._try_env_var()
            if password:
                return password
        
        # 3. Fall back to interactive prompt
        return self._interactive_prompt()
    
    def _try_env_var(self) -> Optional[str]:
        """Try to get password from environment variable"""
        if not self.config.password_env_var:
            return None
        
        print(f"🔐 Checking environment variable '{self.config.password_env_var}'...")
        
        password = os.environ.get(self.config.password_env_var)
        if password:
            print(f"✅ Found password in ${self.config.password_env_var}")
            return password
        else:
            print(f"⚠️  Environment variable ${self.config.password_env_var} not set")
        
        return None
    
    def _interactive_prompt(self) -> Optional[str]:
        """Prompt user for password interactively"""
        env_type = detect_environment()
        hostname = self.config.cluster_host
        username = self.config.username
        
        prompt = f"Password for {username}@{hostname}: "
        
        print(f"\n🔐 Please enter password for {username}@{hostname}")
        
        if env_type == 'notebook' and not is_colab():
            # Use GUI popup for notebooks
            password = self._gui_password_prompt(prompt)
        elif env_type in ['cli', 'script', 'terminal']:
            # Use getpass for CLI
            password = getpass.getpass(prompt)
        elif env_type == 'colab':
            # Google Colab special handling
            from google.colab import auth
            password = auth.getpass(prompt)
        else:
            # Fallback to basic input
            password = getpass.getpass(prompt)
        
        
        return password
```

#### 4. Real Cluster Validation Framework

Create `clustrix/validation.py` (not built; no such module exists):

```python
"""Real cluster validation utilities"""

def validate_cluster_auth(config: ClusterConfig, password: str = None) -> bool:
    """Validate authentication works on real cluster"""
    try:
        # Try to establish SSH connection
        client = paramiko.SSHClient()
        configure_host_key_policy(client, config)  # clustrix/ssh_security.py
        
        # Try password auth if provided
        if password:
            client.connect(
                hostname=config.cluster_host,
                username=config.username,
                password=password,
                timeout=10,
                look_for_keys=False  # Don't try keys yet
            )
            print(f"✅ Password authentication successful to {config.cluster_host}")
            client.close()
            return True
            
    except paramiko.AuthenticationException:
        print(f"❌ Password authentication failed to {config.cluster_host}")
        return False
    except Exception as e:
        print(f"⚠️  Connection error: {e}")
        return False

def validate_ssh_key_auth(config: ClusterConfig) -> bool:
    """Validate SSH key authentication works"""
    try:
        client = paramiko.SSHClient()
        configure_host_key_policy(client, config)  # clustrix/ssh_security.py
        
        # Try SSH key auth
        client.connect(
            hostname=config.cluster_host,
            username=config.username,
            timeout=10,
            look_for_keys=True,
            allow_agent=True
        )
        
        # Run simple command to verify
        stdin, stdout, stderr = client.exec_command("echo 'SSH key auth working'")
        result = stdout.read().decode().strip()
        
        client.close()
        
        if result == "SSH key auth working":
            return True
            
    except Exception as e:
        print(f"SSH key auth error: {e}")
        
    return False

def validate_kerberos_auth(config: ClusterConfig) -> bool:
    """Validate Kerberos authentication if applicable"""
    # Check if this is a Kerberos-enabled cluster
    kerberos_clusters = ['hpc2.example.edu', 'hpc.example.edu']
    
    if not any(config.cluster_host.endswith(cluster) for cluster in kerberos_clusters):
        return True  # Not a Kerberos cluster
    
    try:
        # Check for valid ticket
        result = subprocess.run(['klist', '-s'], capture_output=True)
        if result.returncode != 0:
            print("⚠️  No valid Kerberos ticket - run 'kinit' first")
            return False
        
        # Try GSSAPI connection
        client = paramiko.SSHClient()
        configure_host_key_policy(client, config)  # clustrix/ssh_security.py
        
        client.connect(
            hostname=config.cluster_host,
            username=config.username,
            gss_auth=True,
            gss_kex=True,
            timeout=10
        )
        
        print(f"✅ Kerberos authentication successful to {config.cluster_host}")
        client.close()
        return True
        
    except Exception as e:
        print(f"❌ Kerberos authentication failed: {e}")
        return False
```

#### 5. CLI Interface Enhancement

Update CLI argument parsing:

```python
def add_auth_arguments(parser):
    """Add authentication-related arguments to parser"""
    auth_group = parser.add_argument_group('authentication options')
    
    auth_group.add_argument(
        '--use-env-password',
        action='store_true',
        help='Use environment variable for password'
    )
    
    auth_group.add_argument(
        '--password-env-var',
        type=str,
        default='CLUSTRIX_PASSWORD',
        help='Environment variable containing password (default: CLUSTRIX_PASSWORD)'
    )
    
    auth_group.add_argument(
        '--no-interactive',
        action='store_true',
        help='Disable interactive password prompts (for CI/CD)'
    )
```

## Implementation Plan with Continuous Validation

### Phase 1: Core Infrastructure with Validation (Week 1)

1. **Day 1-2: Basic Framework**
   - Create `AuthenticationManager` class
   - Implement environment variable support
   - Create validation framework
   - **Validate**: Test password auth on gpu.example.edu

2. **Day 3-4: Widget Enhancement**
   - Add dynamic checkbox/field UI
   - Implement widget password handling
   - **Validate**: Test widget flow on gpu

3. **Day 5: Integration**
   - Connect auth manager to executor
   - Test complete flow
   - **Validate**: End-to-end test on both gpu and hpc2

### Phase 2: Enhanced Environment Variable Support (Week 2)

1. **Day 1-2: Advanced Environment Setup**
   - Support multiple environment variable patterns
   - Add secure environment variable validation
   - **Validate**: Test multiple environment variable patterns on gpu

2. **Day 3-4: Integration Testing**
   - Test with different shell environments
   - Add environment variable caching and TTL
   - **Validate**: Test environment variable persistence and security

3. **Day 5: Polish**
   - Error handling for missing variables
   - User feedback and documentation
   - **Validate**: Complete environment variable flow on both clusters

### Phase 3: Advanced Features (Week 3)

1. **Day 1-2: Kerberos Support**
   - Detect Kerberos requirements
   - Implement GSSAPI auth
   - **Validate**: Test on hpc2.example.edu

2. **Day 3-4: Fallback Chain**
   - Complete auth chain implementation
   - Add proper logging
   - **Validate**: Test all fallback scenarios

3. **Day 5: CLI Integration**
   - Add CLI arguments
   - Test non-interactive mode
   - **Validate**: Test CLI on both clusters

### Phase 4: Testing & Documentation (Week 4)

1. **Day 1-2: Unit Tests**
   - Mock-based unit tests
   - Coverage requirements
   - **Validate**: Run test suite

2. **Day 3-4: Integration Tests**
   - Real cluster validation suite
   - Performance testing
   - **Validate**: Full test suite on both clusters

3. **Day 5: Documentation**
   - User guides
   - API documentation
   - **Validate**: Follow docs to set up from scratch

## Validation Scripts

### Continuous Validation Script

```python
#!/usr/bin/env python3
# scripts/validate_auth_continuous.py -- proposed, never created; it imports
# clustrix.validation, which does not exist.

"""Continuous validation for authentication implementation"""

import os
import sys
from clustrix import ClusterConfig
from clustrix.auth_manager import AuthenticationManager
from clustrix.validation import (
    validate_cluster_auth,
    validate_ssh_key_auth,
    validate_kerberos_auth
)

# Test clusters
TEST_CLUSTERS = [
    {
        'name': 'gpu',
        'host': 'gpu.example.edu',
        'type': 'ssh',
        'simple_auth': True,
        'kerberos': False
    },
    {
        'name': 'hpc2',
        'host': 'hpc2.example.edu', 
        'type': 'slurm',
        'simple_auth': False,
        'kerberos': True
    }
]

def validate_implementation(feature_name: str):
    """Validate a feature implementation on all test clusters"""
    print(f"\n{'='*60}")
    print(f"Validating: {feature_name}")
    print('='*60)
    
    for cluster in TEST_CLUSTERS:
        print(f"\n🧪 Testing on {cluster['name']} ({cluster['host']})")
        
        config = ClusterConfig(
            cluster_type=cluster['type'],
            cluster_host=cluster['host'],
            username=os.environ.get('USER'),
            use_env_password=True,
            password_env_var='CLUSTER_PASSWORD'
        )
        
        # Test authentication methods
        auth_manager = AuthenticationManager(config)
        
        # Test password auth if applicable
        if cluster['simple_auth']:
            password = auth_manager.get_password_for_setup()
            if password:
                if validate_cluster_auth(config, password):
                    print("✅ Password authentication working")
                else:
                    print("❌ Password authentication failed")
        
        # Test SSH key auth
        if validate_ssh_key_auth(config):
            print("✅ SSH key authentication working")
        else:
            print("⚠️  SSH key authentication not set up")
        
        # Test Kerberos if applicable
        if cluster['kerberos']:
            if validate_kerberos_auth(config):
                print("✅ Kerberos authentication working")
            else:
                print("⚠️  Kerberos authentication not available")

if __name__ == '__main__':
    if len(sys.argv) > 1:
        feature_name = ' '.join(sys.argv[1:])
    else:
        feature_name = "Current Implementation"
    
    validate_implementation(feature_name)
```

## Testing Strategy

### Widget Manual Testing Requirements

**CRITICAL**: All widget behaviors must be manually tested in a Jupyter notebook environment by a human user. This includes:

1. **Visual Appearance Testing**
   - Verify checkboxes render correctly
   - Confirm text fields appear/disappear as expected
   - Check layout and spacing is appropriate
   - Validate all labels and descriptions are clear

2. **Interactive Behavior Testing**
   - Test checkbox toggling shows/hides text fields
   - Verify password masking works properly
   - Check status messages update correctly
   - Test button interactions work as expected

3. **Authentication Flow Testing**
   - Test SSH setup with different auth method combinations
   - Verify error messages are user-friendly
   - Check success feedback is clear and informative
   - Test widget state persistence during operations

**Human Validation Process**: After each widget implementation phase, a human user must:
- Load the widget in a Jupyter notebook
- Test all interactive elements
- Report back on visual appearance and behavior
- Confirm user experience meets expectations
- Identify any issues with layout, functionality, or clarity

This manual testing is essential because widget rendering and behavior can vary significantly across different Jupyter environments and cannot be fully validated through automated testing alone.

### Unit Tests with Validation

```python
class TestAuthenticationManager:
    """Test authentication manager with real validation"""
    
    def test_env_var_password(self):
        """Test environment variable password retrieval"""
        os.environ['TEST_CLUSTER_PASS'] = 'testpass123'
        
        config = ClusterConfig(
            cluster_type='ssh',
            cluster_host='gpu.example.edu',
            username='testuser',
            use_env_password=True,
            password_env_var='TEST_CLUSTER_PASS'
        )
        
        auth_manager = AuthenticationManager(config)
        password = auth_manager._try_env_var()
        
        assert password == 'testpass123'
        
        # Clean up
        del os.environ['TEST_CLUSTER_PASS']
    
    @pytest.mark.integration
    def test_real_cluster_auth(self):
        """Test authentication on real cluster (requires credentials)"""
        if not os.environ.get('CLUSTRIX_TEST_REAL_CLUSTERS'):
            pytest.skip("Real cluster tests not enabled")
        
        config = ClusterConfig(
            cluster_type='ssh',
            cluster_host='gpu.example.edu',
            username=os.environ.get('USER'),
            use_env_password=True,
            password_env_var='GPU_HOST_PASSWORD'
        )
        
        # Should work if env var is set correctly
        assert validate_cluster_auth(config)
```

## Security Considerations

1. **Password Handling**
   - Never log passwords in any form
   - Clear passwords from memory after use
   - Use secure input methods (getpass, masked widgets)
   - Validate on real clusters using secure connections

2. **Environment Variables**
   - Only read from explicitly specified variables
   - No scanning of all environment variables
   - Clear documentation of which variable is used

3. **Environment Variable Security**
   - Only read from explicitly specified variables
   - Validate environment variable names before access
   - Clear documentation of security implications

## Success Metrics

1. **Functionality**
   - All auth methods work on gpu.example.edu
   - Kerberos auth works on hpc2.example.edu
   - Seamless fallback between methods

2. **User Experience**
   - Clear widget UI with dynamic fields
   - Helpful error messages at each step
   - Successful authentication on first attempt

3. **Security**
   - No password leaks in logs or errors
   - Secure environment variable handling
   - Proper credential caching with appropriate TTL

## Conclusion

This enhanced design provides a complete authentication solution with:
- User-specified environment variable support for secure credential management
- Dynamic widget UI with environment variable configuration
- Continuous validation on real clusters from day one
- Comprehensive fallback chain with clear user feedback
- Secure password and credential handling throughout the system

The implementation plan ensures that every feature is validated on both gpu.example.edu (simple SSH) and hpc2.example.edu (Kerberos/GSSAPI) before moving to the next phase.